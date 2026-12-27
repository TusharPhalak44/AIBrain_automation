import React, { useEffect, useState } from "react";
import { AlertTriangle, CheckCircle2, ChevronDown, Info, Play, RefreshCw, Square, X } from "lucide-react";
import { api } from "../../services/api";
import { useToast } from "../Toast";

const TIMEFRAMES = ["M15", "M30", "H1", "H4"];

const STAGES: { title: string; text: string }[] = [
  {
    title: "1. Create",
    text: "The AI picks one of your markets and writes one complete strategy with its own entry, stop, targets and exit. Strategies are never mixed with each other. A breakout-retest strategy waits for a close beyond a recent high or low, then enters on the first pullback that holds that level.",
  },
  {
    title: "2. First backtest",
    text: "The strategy is replayed on about 3 years of your broker's real price history, including spread, slippage and swap. Most ideas fail here.",
  },
  {
    title: "3. Unseen data",
    text: "It is tested again on periods it was not built on. It must stay profitable with a controlled drawdown, across several months, and with small changes to its settings.",
  },
  {
    title: "4. Stress and final test",
    text: "Costs are made worse on purpose. Then it gets a single run on the most recent data, which is kept locked until this point.",
  },
  {
    title: "5. Demo account",
    text: "A strategy that passes everything starts trading on your demo account by itself. A promising one that is not proven yet can start as a trial with a quarter of the risk.",
  },
  {
    title: "6. Watch",
    text: "Real demo results are tracked. A strategy that is losing after 20 closed trades is retired automatically.",
  },
];

const money = (v: number) => `${v < 0 ? "-" : "+"}$${Math.abs(v).toLocaleString(undefined, { maximumFractionDigits: 0 })}`;

const InfoDialog: React.FC<{ onClose: () => void }> = ({ onClose }) => {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);
  return (
    <div className="fixed inset-0 z-50 bg-black/70 flex items-center justify-center p-4" onClick={onClose}>
      <div
        role="dialog"
        aria-modal="true"
        aria-label="How the Strategy Lab works"
        onClick={(e) => e.stopPropagation()}
        className="bg-[#121824] border border-slate-700 rounded-xl max-w-xl w-full max-h-[85vh] overflow-y-auto p-5 space-y-4 text-sm text-slate-300"
      >
        <div className="flex items-start justify-between gap-3">
          <h2 className="text-base font-bold text-white">How the Strategy Lab works</h2>
          <button onClick={onClose} aria-label="Close" className="p-1 rounded hover:bg-slate-800 text-slate-400">
            <X className="w-4 h-4" />
          </button>
        </div>
        <ol className="space-y-3">
          {STAGES.map((s) => (
            <li key={s.title}>
              <div className="font-bold text-slate-100">{s.title}</div>
              <p className="text-xs leading-relaxed">{s.text}</p>
            </li>
          ))}
        </ol>
        <div className="border-t border-slate-800 pt-3 space-y-2 text-xs leading-relaxed">
          <p>
            <b className="text-slate-100">Swing targets.</b> The next swing levels ahead of the entry become targets 1, 2, 3 and 4. An equal
            part of the trade is closed at each one. After target 1 the stop moves to break-even, then follows one target behind. A trade
            at the smallest lot size cannot be split, so only its stop moves.
          </p>
          <p>
            <b className="text-slate-100">What you do.</b> Choose markets and timeframes, press Save, then Start. Everything after
            that is automatic. You can pause or retire any strategy.
          </p>
          <p>
            <b className="text-slate-100">Live money.</b> Nothing moves to a live account by itself. That always needs your typed approval.
          </p>
          <p>Backtest results do not guarantee future profit.</p>
        </div>
      </div>
    </div>
  );
};

const STATUS: Record<string, { label: string; cls: string; hint: string }> = {
  DEMO_ACTIVE: { label: "Proven", cls: "bg-emerald-950/70 border-emerald-600/60 text-emerald-300", hint: "Passed every test" },
  PROBATION: { label: "On trial", cls: "bg-amber-950/60 border-amber-600/60 text-amber-300", hint: "Profitable on unseen data, but not proven yet" },
  DEMO_PAUSED: { label: "Paused", cls: "bg-slate-900 border-slate-600 text-slate-300", hint: "Not trading" },
  RETIRED: { label: "Retired", cls: "bg-slate-900 border-slate-700 text-slate-500", hint: "Stopped for good" },
};

const Stat: React.FC<{ label: string; value: string; tone?: string }> = ({ label, value, tone }) => (
  <div>
    <div className="text-[10px] text-slate-500">{label}</div>
    <div className={`text-sm font-bold font-mono ${tone || "text-slate-100"}`}>{value}</div>
  </div>
);

const StrategyCard: React.FC<{ w: any; accountIsDemo: boolean; onChanged: () => void }> = ({ w, accountIsDemo, onChanged }) => {
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const [confirmRetire, setConfirmRetire] = useState(false);
  const st = STATUS[w.status] || STATUS.DEMO_PAUSED;
  const t = w.backtest?.unseen;
  const fin = w.backtest?.final;
  const trading = accountIsDemo && w.demo_enabled && ["DEMO", "PROBATION"].includes(w.lifecycle);

  const run = async (fn: () => Promise<any>) => {
    setBusy(true);
    try {
      await fn();
      onChanged();
    } catch (e: any) {
      toast.error("Could not update the strategy", e?.message || String(e));
    } finally {
      setBusy(false);
      setConfirmRetire(false);
    }
  };

  return (
    <div className="bg-slate-950/70 border border-slate-800 rounded-lg p-3 space-y-3">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div>
          <div className="font-bold text-white text-sm">{w.name}</div>
          <div className="text-xs text-slate-400">
            {w.symbol} · {w.timeframe}
            {w.swing_targets ? ` · up to ${w.swing_targets} swing targets` : ""}
          </div>
        </div>
        <span title={st.hint} className={`px-2 py-0.5 rounded border text-xs font-bold ${st.cls}`}>
          {st.label}
        </span>
      </div>

      <div className="grid grid-cols-3 sm:grid-cols-6 gap-3">
        <Stat
          label="Backtest P&L"
          value={t ? money(t.net_pnl_usd) : "n/a"}
          tone={t ? (t.net_pnl_usd >= 0 ? "text-emerald-300" : "text-rose-300") : "text-slate-500"}
        />
        <Stat label="Max drawdown" value={`${Number(t?.max_dd_pct ?? w.backtest_max_dd_pct ?? 0).toFixed(1)}%`} />
        <Stat label="Win rate" value={t ? `${t.win_rate_pct}%` : "n/a"} />
        <Stat label="Profit factor" value={Number(t?.profit_factor ?? w.backtest_pf ?? 0).toFixed(2)} />
        <Stat label="Avg per trade" value={`${Number(t?.expectancy_r ?? w.backtest_expectancy_r ?? 0).toFixed(2)}R`} />
        <Stat label="Trades" value={String(t?.trades ?? w.backtest_trades ?? 0)} />
      </div>
      <div className="text-xs text-slate-400 space-y-0.5">
        {t && (
          <div>
            Unseen data {t.from} to {t.to}, starting from ${Number(w.backtest.start_balance_usd).toLocaleString()}. R is the amount risked per
            trade.
          </div>
        )}
        {fin && (
          <div>
            Final locked test: {money(fin.net_pnl_usd)}, max drawdown {fin.max_dd_pct}%, {fin.trades} trades.
          </div>
        )}
        <div>
          Demo account:{" "}
          {w.demo_trades > 0
            ? `${money(Number(w.demo_net_pnl_usd || 0))} from ${w.demo_trades} closed trades`
            : trading
            ? "running, no closed trades yet"
            : "not trading"}
          .
        </div>
        {w.retire_reason && <div>Retired: {w.retire_reason}</div>}
      </div>

      {w.fits_account === false && (
        <div className="flex gap-2 text-xs text-amber-200 bg-amber-950/40 border border-amber-700/50 rounded p-2">
          <AlertTriangle className="w-4 h-4 shrink-0" />
          <span>
            Too large for your account right now. Its smallest order risks about ${w.min_lot_risk_usd}, and your risk setting allows $
            {w.allowed_risk_usd}. Its orders are likely to be refused.
          </span>
        </div>
      )}

      {w.status !== "RETIRED" && (
        <div className="flex gap-2">
          <button
            disabled={busy}
            onClick={() => run(() => api.aiResearch.toggleWallet(w.id))}
            className="px-3 py-1 rounded bg-slate-800 hover:bg-slate-700 text-slate-100 text-xs font-bold disabled:opacity-50"
          >
            {w.demo_enabled ? "Pause" : "Start on demo"}
          </button>
          <button
            disabled={busy}
            onClick={() => (confirmRetire ? run(() => api.aiResearch.retireWallet(w.id)) : setConfirmRetire(true))}
            onBlur={() => setConfirmRetire(false)}
            className="px-3 py-1 rounded border border-slate-700 hover:border-rose-600 text-slate-300 text-xs disabled:opacity-50"
          >
            {confirmRetire ? "Retire for good?" : "Retire"}
          </button>
        </div>
      )}
    </div>
  );
};

const Chips: React.FC<{ label: string; items: { id: string; label: string }[]; selected: string[]; onToggle: (id: string) => void }> = ({
  label,
  items,
  selected,
  onToggle,
}) => (
  <div className="space-y-1">
    <div className="text-xs text-slate-400">{label}</div>
    <div className="flex flex-wrap gap-1.5">
      {items.map((i) => {
        const on = selected.some((s) => s.toUpperCase() === i.id.toUpperCase());
        return (
          <button
            key={i.id}
            aria-pressed={on}
            onClick={() => onToggle(i.id)}
            className={`px-2 py-1 rounded border text-xs ${
              on ? "bg-cyan-950/70 border-cyan-600/70 text-cyan-100 font-bold" : "bg-slate-900 border-slate-800 text-slate-500 hover:text-slate-300"
            }`}
          >
            {i.label}
          </button>
        );
      })}
    </div>
  </div>
);

const LAST_RESULT: Record<string, string> = { PASS: "Passed", PROBATION: "On trial", NO_SIGNALS: "Found no trades" };

/** One line per market, so a market with no strategy card still shows what was tested and how it went. */
const MarketProgress: React.FC<{ status: any }> = ({ status }) => {
  const [rows, setRows] = useState<any[] | null>(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    if (!status) return;
    let live = true;
    api.aiResearch
      .getMarkets()
      .then((r) => live && (setRows(r), setFailed(false)))
      .catch(() => live && setFailed(true));
    return () => {
      live = false;
    };
  }, [status]);
  if (failed) return <div className="text-xs text-amber-300">Market progress could not be loaded. Press refresh to try again.</div>;
  if (!rows) return null;
  return (
    <section className="space-y-2">
      <h3 className="text-sm font-bold text-slate-100">Progress by market</h3>
      <div className="overflow-x-auto border border-slate-800 rounded-lg">
        <table className="w-full text-xs text-left text-slate-300">
          <thead className="text-slate-500">
            <tr>
              <th className="p-2 font-normal">Market</th>
              <th className="p-2 font-normal">Tested</th>
              <th className="p-2 font-normal">Kept</th>
              <th className="p-2 font-normal">Latest test</th>
              <th className="p-2 font-normal">Can it trade?</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <tr key={r.symbol} className="border-t border-slate-800">
                <td className="p-2 font-bold text-white">{r.symbol.replace("#", "")}</td>
                <td className="p-2">{r.tested}</td>
                <td className={`p-2 ${r.kept > 0 ? "text-emerald-300 font-bold" : ""}`}>{r.kept}</td>
                <td className="p-2">
                  {r.last_verdict
                    ? `${LAST_RESULT[r.last_verdict] || "Failed"}${
                        r.last_trades > 0 ? `, profit factor ${r.last_pf.toFixed(2)} over ${r.last_trades} trades` : ""
                      } · ${r.last_tested_ist}`
                    : "Not tested yet"}
                </td>
                <td className={`p-2 ${r.can_scan ? "" : "text-amber-300"}`}>{r.can_scan ? "Yes" : r.scan_note}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="text-xs text-slate-500">A profit factor above 1 means the test made money. A strategy must also pass the other checks to be kept.</p>
    </section>
  );
};

interface Props {
  status: any | null;
  wallet: any[];
  loading: boolean;
  pairs: string[];
  setups: { id: string; label: string }[];
  onRefresh: () => Promise<void> | void;
}

/** Plain-language home of the Strategy Lab: what is running, which strategies are profitable, and the few choices that matter. */
export const StrategyOverview: React.FC<Props> = ({ status, wallet, loading, pairs, setups, onRefresh }) => {
  const toast = useToast();
  const [showInfo, setShowInfo] = useState(false);
  const [showSettings, setShowSettings] = useState(false);
  const [showRetired, setShowRetired] = useState(false);
  const [busy, setBusy] = useState(false);
  const [form, setForm] = useState<{ pairs: string[]; tfs: string[]; setups: string[]; retest: boolean; auto: boolean } | null>(null);

  useEffect(() => {
    if (!status) return;
    setForm({
      pairs: status.enabled_pairs || [],
      tfs: status.timeframes || [],
      setups: (status.enabled_setups || []).filter((s: string) => setups.some((x) => x.id === s)),
      retest: status.research_focus === "BREAKOUT_RETEST",
      auto: Boolean(status.auto_demo_enabled),
    });
  }, [status, setups]);

  const flip = (list: string[], id: string) => {
    const on = list.some((x) => x.toUpperCase() === id.toUpperCase());
    if (!on) return [...list, id];
    return list.length > 1 ? list.filter((x) => x.toUpperCase() !== id.toUpperCase()) : list;
  };

  const act = async (fn: () => Promise<any>, done: string) => {
    setBusy(true);
    try {
      await fn();
      toast.success(done);
      await onRefresh();
    } catch (e: any) {
      toast.error("That did not work", e?.message || String(e));
    } finally {
      setBusy(false);
    }
  };

  const save = () =>
    form &&
    act(
      () =>
        api.aiResearch.updateConfig({
          enabled_pairs: form.pairs,
          timeframes: form.tfs,
          enabled_setups: form.setups,
          research_focus: form.retest ? "BREAKOUT_RETEST" : "ALL",
          auto_demo_enabled: form.auto,
        }),
      "Settings saved"
    );

  const running = Boolean(status?.is_running);
  const accountIsDemo = String(status?.active_account_type || "DEMO") === "DEMO";
  const active = wallet.filter((w) => w.status !== "RETIRED");
  const retired = wallet.filter((w) => w.status === "RETIRED");
  const proven = active.filter((w) => w.status === "DEMO_ACTIVE").length;
  const onDemo = active.filter((w) => accountIsDemo && w.demo_enabled && ["DEMO", "PROBATION"].includes(w.lifecycle)).length;
  const used = status?.daily_trials_used ?? 0;
  const budget = status?.daily_trial_budget ?? 0;
  const tokensOut = status && status.daily_tokens_used >= status.daily_token_budget;
  const pausedFor = running && used >= budget ? "tests" : running && tokensOut ? "AI usage" : null;

  return (
    <div className="space-y-4">
      {showInfo && <InfoDialog onClose={() => setShowInfo(false)} />}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <div className="flex items-center gap-2">
            <h2 className="font-bold text-white text-base">AI Strategy Lab</h2>
            <button
              onClick={() => setShowInfo(true)}
              className="flex items-center gap-1 px-2 py-0.5 rounded-full border border-cyan-700/60 text-cyan-300 hover:bg-cyan-950/60 text-xs"
            >
              <Info className="w-3.5 h-3.5" /> How it works
            </button>
          </div>
          <p className="text-xs text-slate-400">
            {status === null
              ? "Loading..."
              : pausedFor
              ? `Today's limit for ${pausedFor} is used up. It continues at 00:00 UTC.`
              : running
              ? "Running. It creates and tests strategies by itself."
              : "Stopped. Press Start to create and test strategies."}
          </p>
        </div>
        <div className="flex gap-2">
          <button
            disabled={busy || !status}
            onClick={() =>
              act(() => (running ? api.aiResearch.stop() : api.aiResearch.start()), running ? "Strategy Lab stopped" : "Strategy Lab started")
            }
            className={`px-3 py-1.5 rounded-lg text-xs font-bold flex items-center gap-1.5 text-white disabled:opacity-50 ${
              running ? "bg-slate-700 hover:bg-slate-600" : "bg-emerald-600 hover:bg-emerald-500"
            }`}
          >
            {running ? <Square className="w-3 h-3" /> : <Play className="w-3 h-3" />}
            {running ? "Stop" : "Start"}
          </button>
          <button onClick={() => onRefresh()} disabled={loading} aria-label="Refresh" className="p-2 rounded-lg bg-slate-800 hover:bg-slate-700 text-slate-300">
            <RefreshCw className={`w-3.5 h-3.5 ${loading ? "animate-spin" : ""}`} />
          </button>
        </div>
      </div>

      <div className="grid grid-cols-3 gap-3 bg-slate-950/60 border border-slate-800 rounded-lg p-3">
        <Stat label="Tested today" value={`${used} of ${budget}`} />
        <Stat label="Passed every test" value={String(proven)} tone={proven > 0 ? "text-emerald-300" : undefined} />
        <Stat label="Running on demo" value={String(onDemo)} />
      </div>

      <section className="space-y-2">
        <h3 className="text-sm font-bold text-slate-100">Profitable strategies</h3>
        {active.length === 0 ? (
          <div className="text-xs text-slate-400 border border-dashed border-slate-700 rounded-lg p-4">
            None yet. Most ideas fail the tests, and only the ones that make money on unseen data appear here.
          </div>
        ) : (
          active.map((w) => <StrategyCard key={w.id} w={w} accountIsDemo={accountIsDemo} onChanged={onRefresh} />)
        )}
        {retired.length > 0 && (
          <button onClick={() => setShowRetired(!showRetired)} className="text-xs text-slate-500 hover:text-slate-300">
            {showRetired ? "Hide" : "Show"} retired ({retired.length})
          </button>
        )}
        {showRetired && retired.map((w) => <StrategyCard key={w.id} w={w} accountIsDemo={accountIsDemo} onChanged={onRefresh} />)}
      </section>

      <MarketProgress status={status} />

      <section className="border border-slate-800 rounded-lg">
        <button
          onClick={() => setShowSettings(!showSettings)}
          aria-expanded={showSettings}
          className="w-full flex items-center justify-between gap-2 p-3 text-left"
        >
          <span>
            <span className="text-sm font-bold text-slate-100">What the AI works on</span>
            <span className="block text-xs text-slate-400">
              {status
                ? `${(status.enabled_pairs || []).length} markets · ${(status.timeframes || []).join(", ")} · ${
                    status.research_focus === "BREAKOUT_RETEST" ? "breakout retests only" : "all strategy types"
                  }`
                : ""}
            </span>
          </span>
          <ChevronDown className={`w-4 h-4 text-slate-400 transition ${showSettings ? "rotate-180" : ""}`} />
        </button>
        {showSettings && form && (
          <div className="p-3 pt-0 space-y-3">
            <Chips label="Markets" items={pairs.map((p) => ({ id: p, label: p.replace("#", "") }))} selected={form.pairs} onToggle={(id) => setForm({ ...form, pairs: flip(form.pairs, id) })} />
            <Chips
              label="Timeframes"
              items={Array.from(new Set([...TIMEFRAMES, ...form.tfs])).map((t) => ({ id: t, label: t }))}
              selected={form.tfs}
              onToggle={(id) => setForm({ ...form, tfs: flip(form.tfs, id) })}
            />
            {!form.retest && <Chips label="Setups (each one is tested on its own)" items={setups} selected={form.setups} onToggle={(id) => setForm({ ...form, setups: flip(form.setups, id) })} />}
            <label className="flex items-start gap-2 text-xs text-slate-300 cursor-pointer">
              <input type="checkbox" className="mt-0.5" checked={form.retest} onChange={(e) => setForm({ ...form, retest: e.target.checked })} />
              <span>Only create breakout-retest strategies with swing-by-swing targets</span>
            </label>
            <label className="flex items-start gap-2 text-xs text-slate-300 cursor-pointer">
              <input type="checkbox" className="mt-0.5" checked={form.auto} onChange={(e) => setForm({ ...form, auto: e.target.checked })} />
              <span>Start strategies on the demo account automatically once they pass every test</span>
            </label>
            <button
              onClick={save}
              disabled={busy}
              className="px-3 py-1.5 rounded bg-cyan-600 hover:bg-cyan-500 text-slate-950 text-xs font-bold flex items-center gap-1.5 disabled:opacity-50"
            >
              <CheckCircle2 className="w-3.5 h-3.5" /> Save
            </button>
          </div>
        )}
      </section>
    </div>
  );
};
