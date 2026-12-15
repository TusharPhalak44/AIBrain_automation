import React, { useState } from "react";
import { ShieldCheck, Sparkles } from "lucide-react";
import { LearningEnginePanel } from "./LearningEnginePanel";
import { AIResearchPanel } from "./AIResearchPanel";

/**
 * Single canonical home for:
 * 1. Live Gate Rules (`learned_pair_rules` lifecycle, shadow CI, contradictions) + Edge & Scorecards
 * 2. LLM Guidance Rules (`operator_rules` DO/DON'T rules fed only to the Strategy Generator LLM):
 *    the full editor (add / parse preview / test / confirm / toggle / delete / bulk actions) lives
 *    here only; Strategy Lab no longer shows a second copy.
 */
export const RulesLearningTab: React.FC = () => {
  const [subTab, setSubTab] = useState<"GATE_ENGINE" | "LLM_GUIDANCE">("GATE_ENGINE");

  return (
    <div className="space-y-4 max-w-7xl mx-auto pb-10">
      {/* Sub-navigation bar cleanly separating Live Gate Rules from LLM Guidance Rules */}
      <div className="flex flex-wrap items-center justify-between gap-2 bg-[#121824] border border-slate-800 rounded-xl px-3 py-2">
        <div className="flex items-center gap-1.5">
          <button
            onClick={() => setSubTab("GATE_ENGINE")}
            className={`px-3 py-1.5 rounded-lg text-xs font-bold flex items-center gap-1.5 transition ${
              subTab === "GATE_ENGINE"
                ? "bg-indigo-600 text-white shadow"
                : "bg-slate-900 text-slate-400 hover:text-white"
            }`}
          >
            <ShieldCheck className="w-3.5 h-3.5" />
            <span>Live Gate Rules &amp; Edge Engine</span>
          </button>
          <button
            onClick={() => setSubTab("LLM_GUIDANCE")}
            className={`px-3 py-1.5 rounded-lg text-xs font-bold flex items-center gap-1.5 transition ${
              subTab === "LLM_GUIDANCE"
                ? "bg-rose-600 text-white shadow"
                : "bg-slate-900 text-slate-400 hover:text-white"
            }`}
          >
            <Sparkles className="w-3.5 h-3.5" />
            <span>LLM Guidance Rules (DO / DON&apos;T)</span>
          </button>
        </div>
        <span className="text-[11px] font-mono text-slate-400">
          Live Gates (learned_pair_rules) block trades · LLM Guidance (operator_rules) only steers the strategy generator
        </span>
      </div>

      {subTab === "GATE_ENGINE" && <LearningEnginePanel />}
      {subTab === "LLM_GUIDANCE" && <AIResearchPanel rulesOnly />}
    </div>
  );
};
