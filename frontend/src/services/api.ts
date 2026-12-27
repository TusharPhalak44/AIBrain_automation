/**
 * Centralized API Service Layer for XM Global MT5 Portal V2.
 * Strictly maps 1-to-1 to FastAPI routes with encoded symbol handling.
 */

const API_BASE = (import.meta.env.VITE_API_URL || "").replace(/\/+$/, "");

// Phase 0.1 / Phase 4.5: Store API Bearer token strictly in memory by default,
// with opt-in sessionStorage persistence for the current browser tab ONLY (NEVER localStorage).
const SESSION_TOKEN_KEY = "tp_portal_session_token";
let _inMemoryAuthToken: string | null = (() => {
  try {
    const saved = window.sessionStorage.getItem(SESSION_TOKEN_KEY);
    return saved && saved.trim() ? saved.trim() : null;
  } catch {
    return null;
  }
})();

export function setAuthToken(token: string | null, persistInSession = false): void {
  const cleaned = token && token.trim() ? token.trim() : null;
  _inMemoryAuthToken = cleaned;
  try {
    if (cleaned && persistInSession) {
      window.sessionStorage.setItem(SESSION_TOKEN_KEY, cleaned);
    } else {
      window.sessionStorage.removeItem(SESSION_TOKEN_KEY);
    }
  } catch {
    // Ignore storage access errors in restricted contexts
  }
}

export function getAuthToken(): string | null {
  return _inMemoryAuthToken;
}

export function clearAuthToken(): void {
  _inMemoryAuthToken = null;
  try {
    window.sessionStorage.removeItem(SESSION_TOKEN_KEY);
  } catch {
    // Ignore
  }
}

async function request<T>(url: string, options: RequestInit = {}): Promise<T> {
  const fullUrl = API_BASE ? `${API_BASE}${url}` : url;
  const headers: Record<string, string> = {
    Accept: "application/json",
    ...(options.headers as Record<string, string>),
  };

  if (_inMemoryAuthToken && !headers["Authorization"]) {
    headers["Authorization"] = `Bearer ${_inMemoryAuthToken}`;
  }

  if (options.body && typeof options.body === "string" && !headers["Content-Type"]) {
    headers["Content-Type"] = "application/json";
  }

  const response = await fetch(fullUrl, { ...options, headers });

  if (response.status === 401) {
    window.dispatchEvent(new CustomEvent("aibrain-auth-required"));
  }

  if (!response.ok) {
    let errorDetail = `HTTP ${response.status}: ${response.statusText}`;
    try {
      const errorJson = await response.json();
      if (errorJson.detail) {
        errorDetail = typeof errorJson.detail === "string" ? errorJson.detail : errorJson.detail.message || JSON.stringify(errorJson.detail);
      } else if (errorJson.message) {
        errorDetail = errorJson.message;
      }
    } catch {
      // Ignore JSON parse error on non-JSON response
    }
    throw new Error(errorDetail);
  }

  return response.json();
}

/**
 * Authenticated binary/text file download helper (sends Authorization Bearer token,
 * unlike window.open which would fail with HTTP 401 on protected routes).
 */
export async function downloadAuthenticatedFile(url: string, fallbackFilename: string): Promise<void> {
  const fullUrl = API_BASE ? `${API_BASE}${url}` : url;
  const headers: Record<string, string> = {};
  if (_inMemoryAuthToken) {
    headers["Authorization"] = `Bearer ${_inMemoryAuthToken}`;
  }

  const response = await fetch(fullUrl, { method: "GET", headers });
  if (response.status === 401) {
    window.dispatchEvent(new CustomEvent("aibrain-auth-required"));
    throw new Error("Authentication required to download file.");
  }
  if (!response.ok) {
    let errorDetail = `HTTP ${response.status}: ${response.statusText}`;
    try {
      const errorJson = await response.json();
      if (errorJson.detail) {
        errorDetail = typeof errorJson.detail === "string" ? errorJson.detail : errorJson.detail.message || JSON.stringify(errorJson.detail);
      }
    } catch {
      // ignore non-JSON body
    }
    throw new Error(errorDetail);
  }

  const disposition = response.headers.get("Content-Disposition") || "";
  const match = disposition.match(/filename="?([^";]+)"?/i);
  const filename = match?.[1] || fallbackFilename;

  const blob = await response.blob();
  const objectUrl = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = objectUrl;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  window.setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
}

export const api = {
  settings: {
    get: () => request<any>("/api/settings"),
    update: (payload: any) =>
      request<any>("/api/settings", {
        method: "POST",
        body: JSON.stringify(payload),
      }),
    testGemini: (apiKey?: string, model?: string, role?: "screen" | "decision") =>
      request<any>("/api/settings/test-gemini", {
        method: "POST",
        body: JSON.stringify({ api_key: apiKey, model, role }),
      }),
    getGeminiModels: () => request<any>("/api/settings/gemini-models"),
  },

  accounts: {
    getLiveState: () => request<any>("/api/accounts/live-state"),
    getProfiles: () => request<any[]>("/api/accounts/profiles"),
    getProfile: (type: string) => request<any>(`/api/accounts/${encodeURIComponent(type)}`),
    saveProfile: (type: string, payload: any) =>
      request<any>(`/api/accounts/${encodeURIComponent(type)}`, {
        method: "PUT",
        body: JSON.stringify(payload),
      }),
    connect: (payload?: {
      account_type?: string;
      login_id?: string | number;
      password?: string;
      server_name?: string;
      terminal_path?: string;
    }) =>
      request<any>("/api/accounts/connect", {
        method: "POST",
        body: JSON.stringify(payload || {}),
      }),
    syncSymbols: () =>
      request<any>("/api/accounts/sync", {
        method: "POST",
      }),
    detectPath: () =>
      request<any>("/api/accounts/detect-path", {
        method: "POST",
      }),
    requestLiveChallenge: () =>
      request<{
        challenge_code: string;
        required_input: string;
        expires_in_sec: number;
        expires_at_utc: string;
      }>("/api/accounts/live-challenge", {
        method: "POST",
      }),
    switch: (targetAccountType: string, actionOnPositions = "KEEP_EA_PROTECTED", confirmToken?: string) =>
      request<any>("/api/accounts/switch", {
        method: "POST",
        body: JSON.stringify({
          target_account_type: targetAccountType,
          action_on_positions: actionOnPositions,
          confirm_token: confirmToken,
        }),
      }),
  },

  instruments: {
    getAll: () => request<any[]>("/api/instruments"),
  },

  pairs: {
    list: () => request<any[]>("/api/pairs"),
    update: (symbol: string, payload: any) =>
      request<any>(`/api/pairs/${encodeURIComponent(symbol)}`, {
        method: "PUT",
        body: JSON.stringify(payload),
      }),
    assignStrategy: (symbol: string, payload: { scalp_strategy_id?: number; swing_strategy_id?: number }) =>
      request<any>(`/api/pairs/${encodeURIComponent(symbol)}/assign-strategy`, {
        method: "POST",
        body: JSON.stringify(payload),
      }),
  },

  candles: {
    get: (symbol: string, timeframe = "M15", count = 250) =>
      request<any>(`/api/candles/${encodeURIComponent(symbol)}?timeframe=${timeframe}&count=${count}`),
  },

  trades: {
    getSummary: () => request<any>("/api/trades/live-summary"),
    getHistory: (params: { account_type?: string; symbol?: string; scope?: string; limit?: number } = {}) => {
      const q = new URLSearchParams();
      if (params.account_type) q.append("account_type", params.account_type);
      if (params.symbol) q.append("symbol", params.symbol);
      if (params.scope) q.append("scope", params.scope);
      if (params.limit) q.append("limit", String(params.limit));
      return request<any[]>(`/api/trades?${q.toString()}`);
    },
    executeManualOrder: (payload: {
      symbol: string;
      order_type: "BUY" | "SELL";
      lots: number;
      sl: number;
      tp?: number;
      comment?: string;
    }) =>
      request<any>("/api/trades/execute", {
        method: "POST",
        body: JSON.stringify(payload),
      }),
    panicFlatten: () =>
      request<any>("/api/trades/panic-flatten", {
        method: "POST",
      }),
    closePosition: (ticket: number) =>
      request<any>(`/api/trades/${ticket}/close`, {
        method: "POST",
      }),
    getAuditTrail: (tradeId: number) =>
      request<any>(`/api/trades/${tradeId}/audit-trail`),
  },

  ai: {
    getReports: (params: { symbol?: string; account_type?: string; limit?: number } = {}) => {
      const q = new URLSearchParams();
      if (params.symbol) q.append("symbol", params.symbol);
      if (params.account_type) q.append("account_type", params.account_type);
      if (params.limit) q.append("limit", String(params.limit));
      return request<any[]>(`/api/ai/reports?${q.toString()}`);
    },
    scanPair: (symbol: string) =>
      request<any>(`/api/ai/scan/${encodeURIComponent(symbol)}`, {
        method: "POST",
      }),
    scanAll: () =>
      request<any>("/api/ai/scan-all", {
        method: "POST",
      }),
    getAttribution: (accountType?: string) => {
      const q = new URLSearchParams();
      if (accountType) q.append("account_type", accountType);
      return request<any>(`/api/ai/attribution?${q.toString()}`);
    },
    applyAttributionSuggestions: (accountType?: string) => {
      const q = new URLSearchParams();
      if (accountType) q.append("account_type", accountType);
      return request<any>(`/api/ai/attribution/apply-suggestions?${q.toString()}`, {
        method: "POST",
      });
    },
    updateInterval: (payload: { global_scan_interval_sec?: number; pair_intervals?: Record<string, number> }) =>
      request<any>("/api/ai/interval", {
        method: "POST",
        body: JSON.stringify(payload),
      }),
    stageCopilot: (payload: {
      symbol: string;
      mode?: string;
      direction: string;
      entry_price: number;
      sl: number;
      tp1: number;
      tp2: number;
      lots?: number;
      ai_analysis_summary?: string;
    }) =>
      request<any>("/api/ai/copilot/stage", {
        method: "POST",
        body: JSON.stringify(payload),
      }),
    approveCopilot: (tradeId: number) =>
      request<any>(`/api/ai/copilot/${tradeId}/approve`, {
        method: "POST",
      }),
    rejectCopilot: (tradeId: number) =>
      request<any>(`/api/ai/copilot/${tradeId}/reject`, {
        method: "POST",
      }),
    getNews: (symbol?: string) => {
      const q = symbol ? `?symbol=${encodeURIComponent(symbol)}` : "";
      return request<any>(`/api/ai/news${q}`);
    },
    getRules: async (params: { symbol?: string; status?: string; mode?: string } = {}) => {
      const q = new URLSearchParams();
      if (params.symbol) q.append("symbol", params.symbol);
      if (params.status) q.append("status", params.status);
      if (params.mode) q.append("mode", params.mode);
      const res = await request<any>(`/api/ai-brain/rules?${q.toString()}`);
      if (Array.isArray(res)) return res;
      if (res && Array.isArray(res.rules)) return res.rules;
      return [];
    },
    getRulesVault: (params: { symbol?: string; status?: string; mode?: string } = {}) => {
      const q = new URLSearchParams();
      if (params.symbol) q.append("symbol", params.symbol);
      if (params.status) q.append("status", params.status);
      if (params.mode) q.append("mode", params.mode);
      return request<any>(`/api/ai-brain/rules?${q.toString()}`);
    },
    updateRuleStatus: (ruleId: number, status: string) =>
      request<any>(`/api/learning/rules/${ruleId}/status`, {
        method: "POST",
        body: JSON.stringify({ status }),
      }),
    deleteRule: (ruleId: number) =>
      request<any>(`/api/ai-brain/rules/${ruleId}`, {
        method: "DELETE",
      }),
    resetCircuitBreaker: () =>
      request<any>("/api/ai-brain/circuit-breaker/reset", {
        method: "POST",
      }),
    runForensics: (tradeId: number) =>
      request<any>(`/api/ai/forensics/${tradeId}`, {
        method: "POST",
      }),
    getUpcomingSetups: () => request<any>("/api/ai-brain/upcoming-setups"),
    getWaitReasons: (hours = 24, symbol?: string) => {
      const q = new URLSearchParams({ hours: String(hours) });
      if (symbol) q.append("symbol", symbol);
      return request<any>(`/api/ai-brain/wait-reasons?${q.toString()}`);
    },
    getStatus: () => request<any>("/api/ai-brain/status"),
    getRiskGuardrails: () => request<any>("/api/ai-brain/risk-guardrails"),
    getPatternMemory: (symbol?: string) => {
      const q = symbol ? `?symbol=${encodeURIComponent(symbol)}` : "";
      return request<any[]>(`/api/ai/pattern-memory${q}`);
    },
    getPendingLimits: () => request<any[]>("/api/ai/pending-limits"),
    getCacheStatus: () => request<any>("/api/ai/cache/status"),
    clearCache: (forceAll: boolean = false) =>
      request<any>(`/api/ai/cache/clear${forceAll ? "?force_all=true" : ""}`, {
        method: "POST",
      }),
    updateCacheConfig: (payload: { auto_daily_enabled?: boolean; daily_purge_hour_utc?: number }) =>
      request<any>("/api/ai/cache/config", {
        method: "PATCH",
        body: JSON.stringify(payload),
      }),
    getScannerConfig: () => request<any>("/api/ai/scanner/config"),
    updateScannerConfig: (payload: {
      global_scan_interval_sec?: number;
      scalp_planning_tf?: string;
      scalp_execution_tf?: string;
      swing_planning_tf?: string;
      swing_execution_tf?: string;
      pair_enabled_map?: Record<string, boolean>;
      pair_configs?: Record<string, any>;
    }) =>
      request<any>("/api/ai/scanner/config", {
        method: "POST",
        body: JSON.stringify(payload),
      }),
    getPromptPreview: (symbol: string = "GOLD#") =>
      request<any>(`/api/ai/prompt-preview?symbol=${encodeURIComponent(symbol)}`),
    togglePair: (symbol: string) =>
      request<any>(`/api/ai/pairs/${encodeURIComponent(symbol)}/toggle`, {
        method: "POST",
      }),
    reconcileMT5: () =>
      request<any>("/api/ai-brain/reconcile-mt5", {
        method: "POST",
      }),
    getSavedStrategies: () => request<any[]>("/api/ai-brain/saved-strategies"),
    createSavedStrategy: (payload: any) =>
      request<any>("/api/ai-brain/saved-strategies", {
        method: "POST",
        body: JSON.stringify(payload),
      }),
    applySavedStrategy: (id: number, payload?: any) =>
      request<any>(`/api/ai-brain/saved-strategies/${id}/apply`, {
        method: "POST",
        body: JSON.stringify(payload || {}),
      }),
    sendSavedStrategyToShadow: (
      id: number,
      payload?: { combination_id?: number; approved_by?: string; reason?: string }
    ) =>
      request<any>(`/api/ai-brain/saved-strategies/${id}/send-to-shadow`, {
        method: "POST",
        body: JSON.stringify(payload || {}),
      }),
    deleteSavedStrategy: (id: number) =>
      request<any>(`/api/ai-brain/saved-strategies/${id}`, {
        method: "DELETE",
      }),
    getPositionMonitorEvents: () => request<any>("/api/ai-brain/positions/monitor-events"),
    positionBreakeven: (ticket: number) =>
      request<any>(`/api/ai-brain/positions/${ticket}/breakeven`, { method: "POST" }),
    positionLockProfit: (ticket: number) =>
      request<any>(`/api/ai-brain/positions/${ticket}/lock-profit`, { method: "POST" }),
    positionPartialClose: (ticket: number) =>
      request<any>(`/api/ai-brain/positions/${ticket}/partial-close`, { method: "POST" }),
    positionCloseNow: (ticket: number) =>
      request<any>(`/api/ai-brain/positions/${ticket}/close`, { method: "POST" }),
    positionAttachSl: (ticket: number) =>
      request<any>(`/api/ai-brain/positions/${ticket}/attach-sl`, { method: "POST" }),
    getTradePlans: (symbol?: string, status?: string) => {
      const q = new URLSearchParams();
      if (symbol) q.append("symbol", symbol);
      if (status) q.append("status", status);
      return request<any>(`/api/ai/trade-plans?${q.toString()}`);
    },
    getM15Targets: (symbol: string, direction = "BUY", mode = "SCALP") =>
      request<any>(
        `/api/ai/m15-targets/${encodeURIComponent(symbol)}?direction=${encodeURIComponent(direction)}&mode=${encodeURIComponent(mode)}`
      ),
    analyzeLiveTrade: (tradeId: number) =>
      request<any>(`/api/ai/autopsies/analyze-trade/${tradeId}`, { method: "POST" }),
    analyzeBacktestLosses: (runId: number) =>
      request<any>(`/api/ai/autopsies/analyze-backtest/${runId}`, { method: "POST" }),
    getAutopsies: (params: { symbol?: string; mode?: string; mistake_category?: string; source?: string } = {}) => {
      const q = new URLSearchParams();
      if (params.symbol) q.append("symbol", params.symbol);
      if (params.mode) q.append("mode", params.mode);
      if (params.mistake_category) q.append("mistake_category", params.mistake_category);
      if (params.source) q.append("source", params.source);
      return request<any>(`/api/ai/autopsies?${q.toString()}`);
    },
    validateCandidateRule: (payload: any) =>
      request<any>("/api/ai/rules/validate-candidate", {
        method: "POST",
        body: JSON.stringify(payload),
      }),
  },

  get aiBrain() {
    return this.ai;
  },

  strategies: {
    list: () => request<any[]>("/api/strategies"),
    validate: (code: string) =>
      request<any>("/api/strategies/validate", {
        method: "POST",
        body: JSON.stringify({ python_code: code }),
      }),
    create: (payload: { name: string; description?: string; target_mode: string; python_code: string; default_params?: any }) =>
      request<any>("/api/strategies", {
        method: "POST",
        body: JSON.stringify(payload),
      }),
    update: (id: number, payload: any) =>
      request<any>(`/api/strategies/${id}`, {
        method: "PUT",
        body: JSON.stringify(payload),
      }),
    delete: (id: number) =>
      request<any>(`/api/strategies/${id}`, {
        method: "DELETE",
      }),
    restoreDefaults: () =>
      request<any>("/api/strategies/restore-defaults", {
        method: "POST",
      }),
    deleteBacktest: (runId: number) =>
      request<any>(`/api/strategies/backtests/${runId}`, {
        method: "DELETE",
      }),
    backtest: (payload: any) =>
      request<any>("/api/strategies/backtest", {
        method: "POST",
        body: JSON.stringify(payload),
      }),
    compare: (payload: any) =>
      request<any>("/api/strategies/compare", {
        method: "POST",
        body: JSON.stringify(payload),
      }),
    sweep: (payload: any) =>
      request<any>("/api/strategies/sweep", {
        method: "POST",
        body: JSON.stringify(payload),
      }),
    uploadOhlcv: (payload: { symbol: string; timeframe: string; csv_text?: string; bars_data?: any[] }) =>
      request<any>("/api/strategies/upload-ohlcv", {
        method: "POST",
        body: JSON.stringify(payload),
      }),
    getOhlcvCache: () => request<{ datasets: any[] }>("/api/strategies/ohlcv-cache"),
    getBacktests: (symbol?: string, strategyId?: number) => {
      const q = new URLSearchParams();
      if (symbol) q.append("symbol", symbol);
      if (strategyId) q.append("strategy_id", String(strategyId));
      return request<any[]>(`/api/strategies/backtests?${q.toString()}`);
    },
    saveSnapshot: (payload: {
      backtest_run_id?: number;
      strategy_id?: number;
      custom_label: string;
      symbol: string;
      timeframe: string;
      test_mode: string;
      strategy_code: string;
      params?: any;
      metrics: any;
    }) =>
      request<any>("/api/strategies/save-snapshot", {
        method: "POST",
        body: JSON.stringify(payload),
      }),
    getSavedVault: () => request<any[]>("/api/strategies/saved-vault"),
    deleteSavedVault: (runId: number) =>
      request<any>(`/api/strategies/saved-vault/${runId}`, {
        method: "DELETE",
      }),
  },

  telegram: {
    getRecipients: () => request<any[]>("/api/telegram/recipients"),
    createRecipient: (payload: any) =>
      request<any>("/api/telegram/recipients", {
        method: "POST",
        body: JSON.stringify(payload),
      }),
    deleteRecipient: (id: number) =>
      request<any>(`/api/telegram/recipients/${id}`, {
        method: "DELETE",
      }),
    testMessage: (chatId?: string) => {
      const q = chatId ? `?chat_id=${encodeURIComponent(chatId)}` : "";
      return request<any>(`/api/telegram/test${q}`, {
        method: "POST",
      });
    },
    getConfig: () => request<any>("/api/ai-brain/telegram/config"),
    updateConfig: (payload: any) =>
      request<any>("/api/ai-brain/telegram/config", {
        method: "PATCH",
        body: JSON.stringify(payload),
      }),
    sendTestPreview: (payload: { template_type: string; symbol?: string; chat_id?: string }) =>
      request<any>("/api/ai-brain/telegram/test", {
        method: "POST",
        body: JSON.stringify(payload),
      }),
    detectChatId: () =>
      request<any>("/api/ai-brain/telegram/detect-chat-id", {
        method: "POST",
      }),
  },

  reports: {
    exportUrl: (format = "PDF", accountType?: string, scope = "current") => {
      const q = new URLSearchParams({ format, scope });
      if (accountType) q.append("account_type", accountType);
      return `${API_BASE}/api/reports/export?${q.toString()}`;
    },
    downloadExport: (format = "PDF", accountType?: string, scope = "current") => {
      const q = new URLSearchParams({ format, scope });
      if (accountType) q.append("account_type", accountType);
      const ext = format.toLowerCase() === "excel" ? "xlsx" : format.toLowerCase();
      return downloadAuthenticatedFile(`/api/reports/export?${q.toString()}`, `Performance_Report.${ext}`);
    },
  },

  dbAdmin: {
    getStatus: () => request<any>("/api/db-admin/status"),
    testConnection: (payload: any) =>
      request<any>("/api/db-admin/test-connection", {
        method: "POST",
        body: JSON.stringify(payload),
      }),
    applyConnection: (payload: any) =>
      request<any>("/api/db-admin/apply-connection", {
        method: "POST",
        body: JSON.stringify(payload),
      }),
    switchTarget: (target: string) =>
      request<any>(`/api/db-admin/switch-target?target=${encodeURIComponent(target)}`, {
        method: "POST",
      }),
    exportSqlUrl: () => `${API_BASE}/api/db-admin/export-sql`,
    exportSettingsJsonUrl: () => `${API_BASE}/api/db-admin/export-settings-json`,
    downloadSqlDump: () =>
      downloadAuthenticatedFile("/api/db-admin/export-sql", "xm_trading_v2_dump.sql"),
    downloadSettingsJson: () =>
      downloadAuthenticatedFile("/api/db-admin/export-settings-json", "xm_settings_backup.json"),
    importSettingsJson: (payload: any) =>
      request<any>("/api/db-admin/import-settings-json", {
        method: "POST",
        body: JSON.stringify(payload),
      }),
  },

  health: {
    get: () => request<any>("/api/health"),
    smokeCheck: () =>
      request<any>("/api/health/smoke-check", {
        method: "POST",
      }),
  },

  system: {
    getKpis: (scope: "current" | "all_time" = "current", accountType?: string) => {
      const q = new URLSearchParams({ scope });
      if (accountType) q.append("account_type", accountType);
      return request<any>(`/api/system/kpis?${q.toString()}`);
    },
    getPnlEpochs: () => request<any>("/api/system/pnl-epochs"),
    resetPnl: (payload: { reason?: string; force_with_open_positions?: boolean } = {}) =>
      request<any>("/api/system/reset-pnl", {
        method: "POST",
        body: JSON.stringify(payload),
      }),
    getMetrics: (windowHours = 24, accountType?: string) => {
      const q = new URLSearchParams({ window_hours: String(windowHours) });
      if (accountType) q.append("account_type", accountType);
      return request<any>(`/api/system/metrics?${q.toString()}`);
    },
    checkDivergence: (payload: { account_type?: string; send_alert?: boolean } = {}) =>
      request<any>("/api/system/divergence-check", {
        method: "POST",
        body: JSON.stringify(payload),
      }),
    listBackups: () => request<any>("/api/system/backups"),
    runBackup: (payload: { retention_count?: number; label?: string } = {}) =>
      request<any>("/api/system/backups/run", {
        method: "POST",
        body: JSON.stringify(payload),
      }),
  },

  learning: {
    getOverview: () => request<any>("/api/learning/overview"),
    getScorecards: (minTrades = 15) => request<any>(`/api/learning/scorecards?min_trades=${minTrades}`),
    getRules: () => request<any>("/api/learning/rules"),
    updateRuleStatus: (ruleId: number, status: string) =>
      request<any>(`/api/learning/rules/${ruleId}/status`, {
        method: "POST",
        body: JSON.stringify({ status }),
      }),
    getBlockedOutcomes: (limit = 100) => request<any>(`/api/learning/blocked-outcomes?limit=${limit}`),
    getRuns: (limit = 30) => request<any>(`/api/learning/runs?limit=${limit}`),
    runNow: (payload: Record<string, any> = {}) =>
      request<any>("/api/learning/run-now", {
        method: "POST",
        body: JSON.stringify(payload),
      }),
    explain: (itemId: number, kind: "auto" | "feature" | "trade" = "auto") =>
      request<any>(`/api/learning/explain/${itemId}?kind=${kind}`),
    exportFeaturesCsv: (symbol?: string, status?: string) => {
      const q = new URLSearchParams();
      if (symbol) q.append("symbol", symbol);
      if (status) q.append("status", status);
      const qs = q.toString();
      return downloadAuthenticatedFile(
        `/api/learning/features/export${qs ? `?${qs}` : ""}`,
        "aibrain_trade_features.csv"
      );
    },
    overrideEdgeGate: (payload: { confirmation_text: string; reason: string; duration_hours?: number }) =>
      request<any>("/api/learning/edge-gate/override", {
        method: "POST",
        body: JSON.stringify(payload),
      }),
    getParamSets: (symbol?: string) =>
      request<any[]>(`/api/learning/param-sets${symbol ? `?symbol=${encodeURIComponent(symbol)}` : ""}`),
    approveParamSet: (id: number) =>
      request<any>(`/api/learning/param-sets/${id}/approve`, { method: "POST" }),
  },

  factory: {
    getLeaderboard: (params?: {
      symbol?: string;
      signal_tf?: string;
      session_window?: string;
      status?: string;
      limit?: number;
    }) => {
      const q = new URLSearchParams();
      if (params?.symbol) q.append("symbol", params.symbol);
      if (params?.signal_tf) q.append("signal_tf", params.signal_tf);
      if (params?.session_window) q.append("session_window", params.session_window);
      if (params?.status) q.append("status", params.status);
      if (params?.limit) q.append("limit", String(params.limit));
      const qs = q.toString();
      return request<any>(`/api/factory/leaderboard${qs ? `?${qs}` : ""}`);
    },
    getCombinationDetail: (id: number) => request<any>(`/api/factory/combinations/${id}`),
    getEligibility: (id: number) => request<any>(`/api/factory/combinations/${id}/eligibility`),
    evaluateLifecycle: () =>
      request<any>("/api/factory/lifecycle/evaluate", { method: "POST" }),
    getRuns: (limit = 30) => request<any>(`/api/factory/runs?limit=${limit}`),
    retire: (id: number, reason: string = "Retired by operator") =>
      request<any>(`/api/factory/combinations/${id}/retire`, {
        method: "POST",
        body: JSON.stringify({ reason }),
      }),
    promote: (
      id: number,
      payload: {
        target_status: string;
        approved_by: string;
        manual_approval: boolean;
        confirmation_text?: string;
        reason?: string;
      }
    ) =>
      request<any>(`/api/factory/combinations/${id}/promote`, {
        method: "POST",
        body: JSON.stringify(payload),
      }),
  },

  aiResearch: {
    getStatus: () => request<any>("/api/ai-research/status"),
    getMarkets: () => request<any[]>("/api/ai-research/markets"),
    updateConfig: (payload: {
      daily_trial_budget?: number;
      daily_token_budget?: number;
      new_setup_budget_pct?: number;
      auto_test_proposals?: boolean;
      allow_cross_asset_setups?: boolean;
      enabled_pairs?: string[];
      enabled_setups?: string[];
      timeframes?: string[];
      research_focus?: "ALL" | "BREAKOUT_RETEST";
      auto_demo_enabled?: boolean;
      cycle_interval_sec?: number;
    }) =>
      request<any>("/api/ai-research/config", {
        method: "PUT",
        body: JSON.stringify(payload),
      }),
    start: () => request<any>("/api/ai-research/start", { method: "POST" }),
    stop: () => request<any>("/api/ai-research/stop", { method: "POST" }),
    step: (payload?: {
      auto_execute?: boolean;
      cycle_mode?: "AUTO" | "NEW_SETUP" | "TUNE";
      override_spec?: Record<string, any>;
      override_dsl?: Record<string, any>;
    }) =>
      request<any>("/api/ai-research/step", {
        method: "POST",
        body: JSON.stringify(payload || {}),
      }),
    getSetups: () => request<any>("/api/ai-research/setups"),
    decideSetup: (setupId: number, payload: { action: "KEEP" | "BAN"; reason?: string; decided_by?: string }) =>
      request<any>(`/api/ai-research/setups/${setupId}/decision`, {
        method: "POST",
        body: JSON.stringify(payload),
      }),
    getProposals: (params?: { status?: string; review_status?: string; symbol?: string; limit?: number }) => {
      const q = new URLSearchParams();
      if (params?.status) q.append("status", params.status);
      if (params?.review_status) q.append("review_status", params.review_status);
      if (params?.symbol) q.append("symbol", params.symbol);
      if (params?.limit) q.append("limit", String(params.limit));
      const qs = q.toString();
      return request<any>(`/api/ai-research/proposals${qs ? `?${qs}` : ""}`);
    },
    expireStaleProposals: () =>
      request<any>("/api/ai-research/proposals/expire-stale", {
        method: "POST",
      }),
    bulkRuleAction: (action: "ACTIVATE_CONFIRMED" | "DELETE_INACTIVE") =>
      request<any>("/api/ai-research/rules/bulk-action", {
        method: "POST",
        body: JSON.stringify({ action }),
      }),
    reviewProposal: (
      id: number,
      payload: {
        action: "APPROVE" | "REJECT";
        reason?: string;
        reviewed_by?: string;
        add_rule?: {
          rule_text: string;
          rule_type: "DO" | "DONT";
          scope_pair?: string;
          scope_setup?: string;
          scope_session?: string;
        };
      }
    ) =>
      request<any>(`/api/ai-research/proposals/${id}/review`, {
        method: "POST",
        body: JSON.stringify(payload),
      }),
    getRules: (activeOnly = false) =>
      request<any>(`/api/ai-research/rules${activeOnly ? "?active_only=true" : ""}`),
    previewRule: (payload: {
      rule_text: string;
      rule_type: "DO" | "DONT";
      scope_pair?: string;
      scope_setup?: string;
      scope_session?: string;
      matcher?: Record<string, any>;
    }) =>
      request<any>("/api/ai-research/rules/preview", {
        method: "POST",
        body: JSON.stringify(payload),
      }),
    testRule: (payload: {
      rule_id?: number;
      rule_text?: string;
      rule_type?: "DO" | "DONT";
      scope_pair?: string;
      scope_setup?: string;
      scope_session?: string;
      matcher?: Record<string, any>;
    }) =>
      request<any>("/api/ai-research/rules/test", {
        method: "POST",
        body: JSON.stringify(payload),
      }),
    createRule: (payload: {
      rule_text: string;
      rule_type: "DO" | "DONT";
      scope_pair?: string;
      scope_setup?: string;
      scope_session?: string;
      matcher?: Record<string, any>;
      created_by?: string;
      active?: boolean;
      confirmed?: boolean;
    }) =>
      request<any>("/api/ai-research/rules", {
        method: "POST",
        body: JSON.stringify(payload),
      }),
    confirmRule: (id: number, payload?: { confirmed_by?: string; matcher?: Record<string, any> }) =>
      request<any>(`/api/ai-research/rules/${id}/confirm`, {
        method: "POST",
        body: JSON.stringify(payload || { confirmed_by: "operator" }),
      }),
    updateRule: (id: number, payload: { active?: boolean; rule_text?: string; rule_type?: "DO" | "DONT" }) =>
      request<any>(`/api/ai-research/rules/${id}`, {
        method: "PATCH",
        body: JSON.stringify(payload),
      }),
    deleteRule: (id: number) =>
      request<any>(`/api/ai-research/rules/${id}`, { method: "DELETE" }),
    getDailyDigest: () => request<any>("/api/ai-research/daily-digest"),
    sendDailyDigest: (force = false) =>
      request<any>("/api/ai-research/daily-digest/send", {
        method: "POST",
        body: JSON.stringify({ force }),
      }),
    getWallet: () => request<any>("/api/ai-research/wallet"),
    toggleWallet: (walletId: number) =>
      request<any>(`/api/ai-research/wallet/${walletId}/toggle`, { method: "POST" }),
    retireWallet: (walletId: number, reason = "Manually retired") =>
      request<any>(`/api/ai-research/wallet/${walletId}/retire?reason=${encodeURIComponent(reason)}`, {
        method: "POST",
      }),
    evaluateWallet: () =>
      request<any>("/api/ai-research/wallet/evaluate", { method: "POST" }),
  },

  data: {
    getInventory: () => request<any>("/api/data/inventory"),
    backfill: (payload: { symbol: string; timeframes?: string[]; years?: number }) =>
      request<any>("/api/data/backfill", {
        method: "POST",
        body: JSON.stringify(payload),
      }),
    getQualityReports: (symbol?: string, timeframe?: string) => {
      const q = new URLSearchParams();
      if (symbol) q.append("symbol", symbol);
      if (timeframe) q.append("timeframe", timeframe);
      const qs = q.toString();
      return request<any>(`/api/data/quality-reports${qs ? `?${qs}` : ""}`);
    },
  },
};

