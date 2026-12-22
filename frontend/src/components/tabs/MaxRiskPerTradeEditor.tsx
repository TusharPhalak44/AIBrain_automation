import React, { useState } from "react";
import { api } from "../../services/api";
import { useToast } from "../Toast";

// Same limits as the server; $250 is the default cap on all open risk together
const RISK_CAP_MIN = 5;
const RISK_CAP_MAX = 250;

interface Props {
  value: number | null;
  onSaved: () => Promise<void> | void;
}

/** Lets the operator raise or lower the dollar cap per trade. Orders read it fresh, so no restart is needed. */
export const MaxRiskPerTradeEditor: React.FC<Props> = ({ value, onSaved }) => {
  const toast = useToast();
  const [draft, setDraft] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const text = draft ?? (value === null ? "" : String(value));
  const num = Number(text);
  const valid = text.trim() !== "" && num >= RISK_CAP_MIN && num <= RISK_CAP_MAX;
  const changed = draft !== null && num !== value;
  const showError = draft !== null && !valid;

  const save = async () => {
    setSaving(true);
    try {
      await api.settings.update({ max_dollar_risk_per_trade: num });
      await onSaved();
      setDraft(null);
      toast.success("Maximum risk saved", `New trades can risk up to $${num}. Open trades are not changed.`);
    } catch (e: any) {
      toast.error("Could not save the maximum risk", e?.message || String(e));
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="py-1 border-b border-slate-900 space-y-1">
      <div className="flex justify-between items-center gap-2">
        <label htmlFor="max-risk-per-trade" className="text-slate-400">
          Maximum Risk Per Trade ($):
        </label>
        <span className="flex items-center gap-1.5">
          <input
            id="max-risk-per-trade"
            type="number"
            min={RISK_CAP_MIN}
            max={RISK_CAP_MAX}
            step={5}
            value={text}
            disabled={value === null || saving}
            onChange={(e) => setDraft(e.target.value)}
            className="w-20 bg-slate-950 border border-slate-700 rounded px-2 py-1 text-right text-white font-bold disabled:opacity-50"
          />
          <button
            onClick={save}
            disabled={!valid || !changed || saving}
            className="px-2 py-1 rounded bg-cyan-600 hover:bg-cyan-500 text-slate-950 font-bold disabled:opacity-40"
          >
            Save
          </button>
        </span>
      </div>
      <p className={`text-[10px] ${showError ? "text-amber-300" : "text-slate-500"}`}>
        {showError
          ? `Enter an amount from $${RISK_CAP_MIN} to $${RISK_CAP_MAX}.`
          : "Applies to the next trade. Strategies on trial use a quarter of it."}
      </p>
    </div>
  );
};
