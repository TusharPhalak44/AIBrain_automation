import React, { useState, useEffect, useCallback } from "react";
import { Cpu, Key, CheckCircle2, AlertTriangle, RefreshCw, Save, Sparkles } from "lucide-react";
import { api } from "../../services/api";
import { useToast } from "../Toast";

const MODEL_PRESETS = [
  "gemini-3.5-flash",
  "gemini-3.8-flash",
  "gemini-3.6-flash",
  "gemini-3.5-flash-lite",
  "gemini-3-flash-preview",
  "gemini-3.1-pro-preview",
];

interface TestResultState {
  ok: boolean;
  latency_ms?: number;
  message: string;
}

export const AIModelsCard: React.FC = () => {
  const toast = useToast();
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);

  const [screenModel, setScreenModel] = useState("gemini-3.5-flash");
  const [screenKey, setScreenKey] = useState("");
  const [screenKeyMasked, setScreenKeyMasked] = useState("");

  const [decisionModel, setDecisionModel] = useState("gemini-3.8-flash");
  const [decisionKey, setDecisionKey] = useState("");
  const [decisionKeyMasked, setDecisionKeyMasked] = useState("");

  const [useSameKey, setUseSameKey] = useState(true);

  const [screenBudget, setScreenBudget] = useState(500000);
  const [decisionBudget, setDecisionBudget] = useState(1000000);
  const [radarBudget, setRadarBudget] = useState(1500000);

  const [usage, setUsage] = useState<any>(null);
  const [testingRole, setTestingRole] = useState<"screen" | "decision" | null>(null);
  const [screenTestRes, setScreenTestRes] = useState<TestResultState | null>(null);
  const [decisionTestRes, setDecisionTestRes] = useState<TestResultState | null>(null);

  const loadConfig = useCallback(async () => {
    setLoading(true);
    try {
      const st = await api.settings.get();
      setScreenModel(st.gemini_screen_model || "gemini-3.5-flash");
      setDecisionModel(st.gemini_decision_model || st.gemini_live_model || "gemini-3.8-flash");
      setScreenKeyMasked(st.gemini_screen_api_key_masked || "");
      setDecisionKeyMasked(st.gemini_decision_api_key_masked || st.gemini_api_key_masked || "");
      setUseSameKey(st.gemini_use_same_key !== false);
      setScreenBudget(Number(st.screen_daily_token_budget || 500000));
      setDecisionBudget(Number(st.decision_daily_token_budget || 1000000));
      setRadarBudget(Number(st.radar_daily_token_budget || 1500000));
      setUsage(st.ai_models_usage || null);
    } catch (e: any) {
      toast.error("AI Models Load Failed", e?.message || String(e));
    } finally {
      setLoading(false);
    }
  }, [toast]);

  useEffect(() => {
    loadConfig();
  }, [loadConfig]);

  const handleSave = async () => {
    setSaving(true);
    try {
      const payload: Record<string, any> = {
        gemini_screen_model: screenModel.trim(),
        gemini_decision_model: decisionModel.trim(),
        gemini_use_same_key: useSameKey,
        screen_daily_token_budget: Math.max(25000, Number(screenBudget) || 500000),
        decision_daily_token_budget: Math.max(25000, Number(decisionBudget) || 1000000),
        radar_daily_token_budget: Math.max(50000, Number(radarBudget) || 1500000),
      };
      if (decisionKey.trim()) {
        payload.gemini_decision_api_key = decisionKey.trim();
      }
      if (!useSameKey && screenKey.trim()) {
        payload.gemini_screen_api_key = screenKey.trim();
      }
      const res = await api.settings.update(payload);
      const st = res?.settings || res;
      setScreenKey("");
      setDecisionKey("");
      setScreenKeyMasked(st?.gemini_screen_api_key_masked || screenKeyMasked);
      setDecisionKeyMasked(st?.gemini_decision_api_key_masked || decisionKeyMasked);
      setUsage(st?.ai_models_usage || usage);
      toast.success("AI Models Saved", "Screen/Decision models, encrypted keys, and daily token budgets updated.");
    } catch (e: any) {
      toast.error("Save Failed", e?.message || String(e));
    } finally {
      setSaving(false);
    }
  };

  const handleTest = async (role: "screen" | "decision") => {
    setTestingRole(role);
    const model = role === "screen" ? screenModel.trim() : decisionModel.trim();
    const keyInput = role === "screen" ? (useSameKey ? decisionKey.trim() : screenKey.trim()) : decisionKey.trim();
    try {
      const res = await api.settings.testGemini(keyInput || undefined, model, role);
      const out: TestResultState = {
        ok: true,
        latency_ms: res?.latency_ms,
        message: `OK (${res?.latency_ms ?? 0}ms) · ${res?.model || model}`,
      };
      if (role === "screen") setScreenTestRes(out);
      else setDecisionTestRes(out);
    } catch (e: any) {
      const out: TestResultState = {
        ok: false,
        message: e?.message || String(e),
      };
      if (role === "screen") setScreenTestRes(out);
      else setDecisionTestRes(out);
    } finally {
      setTestingRole(null);
    }
  };

  const screenUsed = Number(usage?.screen_tokens_today || 0);
  const decisionUsed = Number(usage?.decision_tokens_today || 0);
  const radarUsed = Number(usage?.radar_tokens_today || 0);

  const pct = (used: number, budget: number) =>
    budget > 0 ? Math.min(100, Math.round((used / budget) * 100)) : 0;

  return (
    <div className="bg-[#0e1420] border border-slate-800 rounded-2xl p-4 space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-2.5">
          <Cpu className="w-5 h-5 text-indigo-400" />
          <div>
            <h4 className="font-bold text-white text-xs font-mono uppercase">
              AI Models (Two-Tier Screen + Decision)
            </h4>
            <div className="text-[10px] text-slate-400">
              Server-side encrypted keys (masked last 4 chars). Screen filters setups cheaply; Decision builds full plans &amp; Strategy Lab research.
            </div>
          </div>
        </div>
        <div className="flex items-center gap-2">
          <button
            onClick={loadConfig}
            disabled={loading}
            className="px-2.5 py-1.5 rounded-xl text-xs font-mono bg-slate-900 text-slate-300 border border-slate-700 hover:bg-slate-800 flex items-center gap-1"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${loading ? "animate-spin" : ""}`} />
            <span>Refresh</span>
          </button>
          <button
            onClick={handleSave}
            disabled={saving}
            className="px-3 py-1.5 rounded-xl text-xs font-mono font-bold bg-indigo-600 hover:bg-indigo-500 text-white flex items-center gap-1.5 disabled:opacity-50"
          >
            <Save className="w-3.5 h-3.5" />
            <span>{saving ? "Saving..." : "Save AI Models"}</span>
          </button>
        </div>
      </div>

      {/* Use same key checkbox */}
      <label className="inline-flex items-center gap-2 text-xs font-mono text-slate-300 cursor-pointer select-none">
        <input
          type="checkbox"
          checked={useSameKey}
          onChange={(e) => setUseSameKey(e.target.checked)}
          className="rounded border-slate-700 bg-slate-900 text-indigo-500 focus:ring-indigo-500"
        />
        <span>Use same API key for both Screen &amp; Decision models</span>
      </label>

      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        {/* SCREEN MODEL */}
        <div className="p-3.5 rounded-xl bg-slate-900/70 border border-slate-800 space-y-3">
          <div className="flex items-center justify-between">
            <span className="text-xs font-mono font-bold text-cyan-400 uppercase flex items-center gap-1.5">
              <Sparkles className="w-3.5 h-3.5" /> Screen Model (Tier 1)
            </span>
            <button
              onClick={() => handleTest("screen")}
              disabled={testingRole !== null}
              className="px-2.5 py-1 rounded-lg text-[11px] font-mono font-bold bg-cyan-500/20 hover:bg-cyan-500/30 text-cyan-300 border border-cyan-500/40 disabled:opacity-50"
            >
              {testingRole === "screen" ? "Testing..." : "Test"}
            </button>
          </div>

          <div className="space-y-1">
            <label className="text-[10px] font-mono text-slate-400 uppercase">Model Name</label>
            <input
              list="gemini-screen-models"
              value={screenModel}
              onChange={(e) => setScreenModel(e.target.value)}
              placeholder="gemini-3.5-flash"
              className="w-full px-2.5 py-1.5 rounded-lg bg-slate-950 border border-slate-700 text-xs font-mono text-white"
            />
            <datalist id="gemini-screen-models">
              {MODEL_PRESETS.map((m) => (
                <option key={m} value={m} />
              ))}
            </datalist>
          </div>

          <div className="space-y-1">
            <label className="text-[10px] font-mono text-slate-400 uppercase flex items-center gap-1">
              <Key className="w-3 h-3" /> Screen API Key{" "}
              {screenKeyMasked && (
                <span className="text-emerald-400 ml-1">({screenKeyMasked})</span>
              )}
            </label>
            <input
              type="password"
              disabled={useSameKey}
              value={screenKey}
              onChange={(e) => setScreenKey(e.target.value)}
              placeholder={
                useSameKey
                  ? "Using Decision API key"
                  : screenKeyMasked
                  ? `Saved (${screenKeyMasked}) — enter new key to replace`
                  : "Enter Gemini API key"
              }
              className="w-full px-2.5 py-1.5 rounded-lg bg-slate-950 border border-slate-700 text-xs font-mono text-white disabled:opacity-50"
            />
          </div>

          <div className="space-y-1">
            <div className="flex justify-between text-[10px] font-mono">
              <span className="text-slate-400 uppercase">Daily Token Budget</span>
              <span className="text-slate-300">
                {screenUsed.toLocaleString()} / {screenBudget.toLocaleString()} ({pct(screenUsed, screenBudget)}%)
              </span>
            </div>
            <input
              type="number"
              min={25000}
              step={50000}
              value={screenBudget}
              onChange={(e) => setScreenBudget(Number(e.target.value))}
              className="w-full px-2.5 py-1 rounded-lg bg-slate-950 border border-slate-700 text-xs font-mono text-white"
            />
            <div className="w-full h-2 bg-slate-950 rounded-full overflow-hidden border border-slate-800">
              <div
                className={`h-full transition-all ${
                  pct(screenUsed, screenBudget) >= 90 ? "bg-rose-500" : "bg-cyan-500"
                }`}
                style={{ width: `${pct(screenUsed, screenBudget)}%` }}
              />
            </div>
          </div>

          {screenTestRes && (
            <div
              className={`text-[11px] font-mono px-2.5 py-1.5 rounded-lg border flex items-center gap-1.5 ${
                screenTestRes.ok
                  ? "bg-emerald-500/10 border-emerald-500/40 text-emerald-300"
                  : "bg-rose-500/10 border-rose-500/40 text-rose-300"
              }`}
            >
              {screenTestRes.ok ? (
                <CheckCircle2 className="w-3.5 h-3.5 shrink-0" />
              ) : (
                <AlertTriangle className="w-3.5 h-3.5 shrink-0" />
              )}
              <span className="truncate">{screenTestRes.message}</span>
            </div>
          )}
        </div>

        {/* DECISION MODEL */}
        <div className="p-3.5 rounded-xl bg-slate-900/70 border border-slate-800 space-y-3">
          <div className="flex items-center justify-between">
            <span className="text-xs font-mono font-bold text-indigo-400 uppercase flex items-center gap-1.5">
              <Cpu className="w-3.5 h-3.5" /> Decision Model (Tier 2 + Research)
            </span>
            <button
              onClick={() => handleTest("decision")}
              disabled={testingRole !== null}
              className="px-2.5 py-1 rounded-lg text-[11px] font-mono font-bold bg-indigo-500/20 hover:bg-indigo-500/30 text-indigo-300 border border-indigo-500/40 disabled:opacity-50"
            >
              {testingRole === "decision" ? "Testing..." : "Test"}
            </button>
          </div>

          <div className="space-y-1">
            <label className="text-[10px] font-mono text-slate-400 uppercase">Model Name</label>
            <input
              list="gemini-decision-models"
              value={decisionModel}
              onChange={(e) => setDecisionModel(e.target.value)}
              placeholder="gemini-3.8-flash"
              className="w-full px-2.5 py-1.5 rounded-lg bg-slate-950 border border-slate-700 text-xs font-mono text-white"
            />
            <datalist id="gemini-decision-models">
              {MODEL_PRESETS.map((m) => (
                <option key={m} value={m} />
              ))}
            </datalist>
          </div>

          <div className="space-y-1">
            <label className="text-[10px] font-mono text-slate-400 uppercase flex items-center gap-1">
              <Key className="w-3 h-3" /> Decision API Key{" "}
              {decisionKeyMasked && (
                <span className="text-emerald-400 ml-1">({decisionKeyMasked})</span>
              )}
            </label>
            <input
              type="password"
              value={decisionKey}
              onChange={(e) => setDecisionKey(e.target.value)}
              placeholder={
                decisionKeyMasked
                  ? `Saved (${decisionKeyMasked}) — enter new key to replace`
                  : "Enter Gemini API key"
              }
              className="w-full px-2.5 py-1.5 rounded-lg bg-slate-950 border border-slate-700 text-xs font-mono text-white"
            />
          </div>

          <div className="space-y-1">
            <div className="flex justify-between text-[10px] font-mono">
              <span className="text-slate-400 uppercase">Daily Token Budget</span>
              <span className="text-slate-300">
                {decisionUsed.toLocaleString()} / {decisionBudget.toLocaleString()} ({pct(decisionUsed, decisionBudget)}%)
              </span>
            </div>
            <input
              type="number"
              min={25000}
              step={50000}
              value={decisionBudget}
              onChange={(e) => setDecisionBudget(Number(e.target.value))}
              className="w-full px-2.5 py-1 rounded-lg bg-slate-950 border border-slate-700 text-xs font-mono text-white"
            />
            <div className="w-full h-2 bg-slate-950 rounded-full overflow-hidden border border-slate-800">
              <div
                className={`h-full transition-all ${
                  pct(decisionUsed, decisionBudget) >= 90 ? "bg-rose-500" : "bg-indigo-500"
                }`}
                style={{ width: `${pct(decisionUsed, decisionBudget)}%` }}
              />
            </div>
          </div>

          {decisionTestRes && (
            <div
              className={`text-[11px] font-mono px-2.5 py-1.5 rounded-lg border flex items-center gap-1.5 ${
                decisionTestRes.ok
                  ? "bg-emerald-500/10 border-emerald-500/40 text-emerald-300"
                  : "bg-rose-500/10 border-rose-500/40 text-rose-300"
              }`}
            >
              {decisionTestRes.ok ? (
                <CheckCircle2 className="w-3.5 h-3.5 shrink-0" />
              ) : (
                <AlertTriangle className="w-3.5 h-3.5 shrink-0" />
              )}
              <span className="truncate">{decisionTestRes.message}</span>
            </div>
          )}
        </div>
      </div>

      {/* Combined Daily Radar Budget Bar */}
      <div className="p-3 rounded-xl bg-slate-900/60 border border-slate-800/80 space-y-1.5">
        <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] font-mono">
          <span className="text-slate-300 font-bold uppercase">
            Combined Daily Radar Token Budget (ARMED-only above cap)
          </span>
          <div className="flex items-center gap-2">
            <input
              type="number"
              min={50000}
              step={100000}
              value={radarBudget}
              onChange={(e) => setRadarBudget(Number(e.target.value))}
              className="w-32 px-2 py-0.5 rounded bg-slate-950 border border-slate-700 text-xs font-mono text-white text-right"
            />
            <span className="text-slate-400">
              {radarUsed.toLocaleString()} / {radarBudget.toLocaleString()} ({pct(radarUsed, radarBudget)}%)
            </span>
          </div>
        </div>
        <div className="w-full h-2 bg-slate-950 rounded-full overflow-hidden border border-slate-800">
          <div
            className={`h-full transition-all ${
              pct(radarUsed, radarBudget) >= 100
                ? "bg-rose-500"
                : pct(radarUsed, radarBudget) >= 80
                ? "bg-amber-500"
                : "bg-emerald-500"
            }`}
            style={{ width: `${pct(radarUsed, radarBudget)}%` }}
          />
        </div>
      </div>
    </div>
  );
};
