import React, { useEffect, useRef, useState, useMemo, useCallback } from "react";
import {
  createChart,
  IChartApi,
  ISeriesApi,
  ColorType,
  CandlestickSeries,
  HistogramSeries,
} from "lightweight-charts";
import {
  TrendingUp,
  TrendingDown,
  Clock,
  Radio,
  CheckCircle2,
  XCircle,
  AlertCircle,
  Maximize2,
  Layers,
  ArrowUpRight,
  ArrowDownRight,
  ShieldAlert,
  Loader2,
  Sliders,
  DollarSign,
  Percent,
} from "lucide-react";
import { fmtPrice, fmtUsd, fmtLots, safeArr } from "../../utils/format";
import {
  INSTRUMENTS,
  InstrumentInfo,
  AssetClass,
  getInstrument,
  getAssetClassColor,
  formatSymbolPrice,
  isMarketOpen,
  getSymbolSession,
} from "../../constants/instruments";
import { OpenPosition, PlannedTrade, PairSchedule, QuoteData, PendingOrder } from "../../hooks/useLiveStore";
import { api } from "../../services/api";
import { useToast } from "../Toast";
import { PnlEpochBar } from "../common/PnlEpochBar";

interface CockpitTabProps {
  selectedSymbol: string;
  selectedTimeframe: string;
  isMt5Connected: boolean;
  executionMode?: string;
  openPositions: OpenPosition[];
  pendingOrders?: PendingOrder[];
  plannedTrades?: PlannedTrade[];
  pairSchedules: Record<string, PairSchedule>;
  quotes?: Record<string, QuoteData>;
  equity?: number;
  balance?: number;
  onSelectSymbol: (symbol: string) => void;
  onSelectTimeframe: (tf: string) => void;
  onApproveCopilot?: (tradeId: number) => Promise<any>;
  onRejectCopilot?: (tradeId: number) => Promise<any>;
}

const TIMEFRAMES = ["M1", "M5", "M15", "M30", "H1", "H2", "H4", "D1"];

export const CockpitTab: React.FC<CockpitTabProps> = ({
  selectedSymbol,
  selectedTimeframe,
  isMt5Connected,
  executionMode = "AUTO",
  openPositions,
  pendingOrders = [],
  plannedTrades = [],
  pairSchedules,
  quotes = {},
  equity = 100.0,
  balance = 100.0,
  onSelectSymbol,
  onSelectTimeframe,
  onApproveCopilot,
  onRejectCopilot,
}) => {
  const chartContainerRef = useRef<HTMLDivElement>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const candleSeriesRef = useRef<ISeriesApi<"Candlestick"> | null>(null);
  const volumeSeriesRef = useRef<ISeriesApi<"Histogram"> | null>(null);

  const [isLoadingChart, setIsLoadingChart] = useState(false);
  const [chartStatus, setChartStatus] = useState<string>("OK");
  const [candleCount, setCandleCount] = useState<number>(0);
  const [overlays, setOverlays] = useState<any>({});
  const [bottomTab, setBottomTab] = useState<"POSITIONS" | "LIMITS" | "COPILOT" | "M15_TARGETS" | "EXECUTE">("POSITIONS");
  const [copilotBusyId, setCopilotBusyId] = useState<number | null>(null);
  const [m15TargetsData, setM15TargetsData] = useState<any>(null);
  const [m15Dir, setM15Dir] = useState<"BUY" | "SELL">("BUY");
  const [m15Mode, setM15Mode] = useState<"SCALP" | "SWING">("SCALP");
  const [loadingM15Targets, setLoadingM15Targets] = useState(false);

  const loadM15Targets = useCallback(async () => {
    setLoadingM15Targets(true);
    try {
      const res = await api.ai.getM15Targets(selectedSymbol, m15Dir, m15Mode);
      setM15TargetsData(res);
    } catch {
      setM15TargetsData(null);
    } finally {
      setLoadingM15Targets(false);
    }
  }, [selectedSymbol, m15Dir, m15Mode]);

  useEffect(() => {
    if (bottomTab === "M15_TARGETS") {
      loadM15Targets();
    }
  }, [bottomTab, loadM15Targets]);
  const [marketWatchClass, setMarketWatchClass] = useState<"ALL" | AssetClass>("ALL");
  const [closingTicket, setClosingTicket] = useState<number | null>(null);
  const toast = useToast();

  // Manual Execution Form State
  const activeInst = useMemo(() => getInstrument(selectedSymbol), [selectedSymbol]);
  const activeQuote = quotes[selectedSymbol] || quotes[selectedSymbol.replace("#", "")] || {
    bid: 0,
    ask: 0,
    spread_points: activeInst.defaultSpread,
  };

  const [orderLots, setOrderLots] = useState<number>(0.01);
  const [slPrice, setSlPrice] = useState<string>("");
  const [tpPrice, setTpPrice] = useState<string>("");
  const [isExecuting, setIsExecuting] = useState(false);

  // Reset default SL/TP whenever selectedSymbol changes
  useEffect(() => {
    if (activeQuote.bid > 0) {
      const step = 1 / Math.pow(10, activeInst.digits);
      const slDist = (activeInst.defaultSpread * 3 * step) || 1.0;
      setSlPrice(formatSymbolPrice(selectedSymbol, activeQuote.bid - slDist));
      setTpPrice(formatSymbolPrice(selectedSymbol, activeQuote.ask + slDist * 2));
    } else {
      setSlPrice("");
      setTpPrice("");
    }
  }, [selectedSymbol]);

  // Hydrate SL/TP once live quote arrives if fields are still empty
  useEffect(() => {
    if (activeQuote.bid > 0 && !slPrice) {
      const step = 1 / Math.pow(10, activeInst.digits);
      const slDist = (activeInst.defaultSpread * 3 * step) || 1.0;
      setSlPrice(formatSymbolPrice(selectedSymbol, activeQuote.bid - slDist));
      setTpPrice(formatSymbolPrice(selectedSymbol, activeQuote.ask + slDist * 2));
    }
  }, [activeQuote.bid, activeQuote.ask, activeInst.digits, activeInst.defaultSpread, selectedSymbol, slPrice]);

  // Initialize and update Lightweight Chart
  useEffect(() => {
    if (!chartContainerRef.current) return;

    const chart = createChart(chartContainerRef.current, {
      layout: {
        background: { type: ColorType.Solid, color: "#080c14" },
        textColor: "#94A3B8",
        fontSize: 11,
      },
      grid: {
        vertLines: { color: "#131b2c" },
        horzLines: { color: "#131b2c" },
      },
      crosshair: {
        mode: 1,
      },
      rightPriceScale: {
        borderColor: "#1E293B",
      },
      timeScale: {
        borderColor: "#1E293B",
        timeVisible: true,
        secondsVisible: false,
      },
      handleScroll: {
        mouseWheel: true,
        pressedMouseMove: true,
        horzTouchDrag: true,
        vertTouchDrag: true,
      },
      handleScale: {
        axisPressedMouseMove: true,
        mouseWheel: true,
        pinch: true,
      },
      autoSize: true,
    });

    chartRef.current = chart;

    const candleSeries = chart.addSeries(CandlestickSeries, {
      upColor: "#10B981",
      downColor: "#EF4444",
      borderUpColor: "#10B981",
      borderDownColor: "#EF4444",
      wickUpColor: "#10B981",
      wickDownColor: "#EF4444",
    });
    candleSeriesRef.current = candleSeries;

    const volumeSeries = chart.addSeries(HistogramSeries, {
      color: "#06B6D4",
      priceFormat: {
        type: "volume",
      },
      priceScaleId: "",
    });
    volumeSeries.priceScale().applyOptions({
      scaleMargins: {
        top: 0.82,
        bottom: 0,
      },
    });
    volumeSeriesRef.current = volumeSeries;

    return () => {
      chart.remove();
    };
  }, []);

  // Fetch live candles and overlays when symbol or timeframe changes
  useEffect(() => {
    let isCancelled = false;

    async function loadCandles() {
      setIsLoadingChart(true);
      // Clear stale candles from previous pair immediately and sync price scale precision
      setCandleCount(0);
      setOverlays({});
      if (candleSeriesRef.current) {
        const minMove = 1 / Math.pow(10, activeInst.digits);
        candleSeriesRef.current.applyOptions({
          priceFormat: {
            type: "price",
            precision: activeInst.digits,
            minMove,
          },
        });
        candleSeriesRef.current.setData([]);
      }
      if (volumeSeriesRef.current) {
        volumeSeriesRef.current.setData([]);
      }

      try {
        const data = await api.candles.get(selectedSymbol, selectedTimeframe, 250);

        if (isCancelled) return;

        setChartStatus(data.status || "OK");
        if (data.status === "OK" && candleSeriesRef.current && volumeSeriesRef.current) {
          const rawCandles = safeArr<any>(data.candles);
          setCandleCount(rawCandles.length);
          if (rawCandles.length > 0) {
            candleSeriesRef.current.setData(
              rawCandles.map((c) => ({
                time: c.time,
                open: c.open,
                high: c.high,
                low: c.low,
                close: c.close,
              }))
            );

            volumeSeriesRef.current.setData(
              rawCandles.map((c) => ({
                time: c.time,
                value: c.volume,
                color: c.close >= c.open ? "rgba(16, 185, 129, 0.4)" : "rgba(239, 68, 68, 0.4)",
              }))
            );

            chartRef.current?.timeScale().fitContent();
          }

          if (data.overlays) {
            setOverlays(data.overlays);
          }
        }
      } catch (err: any) {
        console.error("Failed to load live candles:", err);
        if (!isCancelled) setChartStatus("ERROR");
      } finally {
        if (!isCancelled) setIsLoadingChart(false);
      }
    }

    loadCandles();
    return () => {
      isCancelled = true;
    };
  }, [selectedSymbol, selectedTimeframe, activeInst.digits]);

  // Close position handler
  const handleClosePosition = async (ticket: number) => {
    setClosingTicket(ticket);
    try {
      const res = await api.ai.positionCloseNow(ticket);
      toast.success("Position Closed", res.message || `Position #${ticket} successfully closed.`);
    } catch (e: any) {
      toast.error("Close Failed", e.message || String(e));
    } finally {
      setClosingTicket(null);
    }
  };

  // 1-Click Live Position Override Handler
  const handlePositionOverride = async (
    ticket: number,
    action: "BE" | "LOCK_05R" | "PARTIAL_50" | "ATTACH_ATR"
  ) => {
    setClosingTicket(ticket);
    try {
      let res: any;
      if (action === "BE") res = await api.ai.positionBreakeven(ticket);
      else if (action === "LOCK_05R") res = await api.ai.positionLockProfit(ticket);
      else if (action === "PARTIAL_50") res = await api.ai.positionPartialClose(ticket);
      else res = await api.ai.positionAttachSl(ticket);
      toast.success("Position Updated", res?.label || res?.message || `Action ${action} applied to #${ticket}.`);
    } catch (e: any) {
      toast.error("Action Failed", e.message || String(e));
    } finally {
      setClosingTicket(null);
    }
  };

  // Manual Buy/Sell Execution
  const handleExecuteOrder = async (orderType: "BUY" | "SELL") => {
    const sl = parseFloat(slPrice);
    const tp = tpPrice ? parseFloat(tpPrice) : undefined;

    if (!sl || isNaN(sl) || sl <= 0) {
      toast.error("Mandatory SL Missing", "A hard Stop Loss price is strictly required (Zero Naked Trades).");
      return;
    }

    const currentPrice = orderType === "BUY" ? activeQuote.ask : activeQuote.bid;
    if (!currentPrice || currentPrice <= 0) {
      toast.error("Live Quote Unavailable", "Wait for live MT5 bid/ask feed before executing a market order.");
      return;
    }
    if (orderType === "BUY" && sl >= currentPrice) {
      toast.error("Invalid SL Geometry", `For BUY, Stop Loss (${sl}) must be strictly below current Ask (${currentPrice}).`);
      return;
    }
    if (orderType === "SELL" && sl <= currentPrice) {
      toast.error("Invalid SL Geometry", `For SELL, Stop Loss (${sl}) must be strictly above current Bid (${currentPrice}).`);
      return;
    }

    setIsExecuting(true);
    try {
      const res = await api.trades.executeManualOrder({
        symbol: selectedSymbol,
        order_type: orderType,
        lots: orderLots,
        sl: sl,
        tp: tp,
        comment: `Manual Portal ${selectedTimeframe}`,
      });
      toast.success(
        `Order Executed: ${orderType} ${orderLots} ${selectedSymbol}`,
        `Executed at ${res.executed_price ?? currentPrice} (Ticket #${res.ticket ?? "NEW"})`
      );
    } catch (e: any) {
      toast.error("Order Execution Failed", e.message || String(e));
    } finally {
      setIsExecuting(false);
    }
  };

  // Filter Market Watch instruments
  const filteredInstruments = useMemo(() => {
    if (marketWatchClass === "ALL") return INSTRUMENTS;
    return INSTRUMENTS.filter((i) => i.assetClass === marketWatchClass);
  }, [marketWatchClass]);

  // Dynamic Margin & Risk calculations
  const priceReference = activeQuote.ask || activeQuote.bid || 1.0;
  const notionalUsd =
    activeInst.assetClass === "FOREX" && activeInst.baseCurrency === "USD"
      ? orderLots * activeInst.contractSize
      : orderLots * activeInst.contractSize * priceReference;
  const estMarginUsd = notionalUsd / 100.0; // 1:100 leverage assumed
  const marginPctOfEquity = equity > 0 ? (estMarginUsd / equity) * 100 : 0;
  const slDist = slPrice ? Math.abs(priceReference - parseFloat(slPrice)) : 0;
  const estRiskUsd = slDist > 0 ? (slDist / (activeInst.tickSize || 0.01)) * activeInst.tickValue * orderLots : 0;
  const riskPctOfEquity = equity > 0 ? (estRiskUsd / equity) * 100 : 0;

  return (
    <div className="grid grid-cols-1 lg:grid-cols-12 gap-3 h-[calc(100vh-100px)] min-h-[640px]">
      {/* Left Column: 14-Pair Market Watch (3 cols) */}
      <div className="lg:col-span-3 bg-[#0f1623] border border-slate-800/80 rounded-xl flex flex-col overflow-hidden shadow-lg">
        {/* Header & Asset Class Filter Pills */}
        <div className="p-2.5 border-b border-slate-800 bg-[#080c14]">
          <div className="flex items-center justify-between mb-2">
            <span className="font-bold text-slate-100 text-xs font-mono tracking-wider flex items-center gap-1.5">
              <span>MARKET WATCH</span>
              <span className="text-[9px] bg-cyan-950 text-cyan-400 px-1.5 py-0.2 rounded font-semibold border border-cyan-800/40">
                14 PAIRS
              </span>
            </span>
            <span className="text-[10px] text-slate-400 font-mono">1s LIVE</span>
          </div>

          <div className="flex items-center gap-1 overflow-x-auto scrollbar-none">
            {(["ALL", "FOREX", "COMMODITIES", "CRYPTO"] as const).map((cls) => {
              const isSel = marketWatchClass === cls;
              return (
                <button
                  key={cls}
                  onClick={() => setMarketWatchClass(cls)}
                  className={`text-[9px] px-2 py-0.5 rounded font-mono font-medium transition ${
                    isSel
                      ? "bg-cyan-500 text-slate-950 font-bold"
                      : "bg-slate-800/80 text-slate-400 hover:text-slate-200"
                  }`}
                >
                  {cls === "ALL" ? "All (14)" : cls === "COMMODITIES" ? "Metals" : cls}
                </button>
              );
            })}
          </div>
        </div>

        {/* 14 Pairs Scrollable List */}
        <div className="flex-1 overflow-y-auto divide-y divide-slate-800/50 p-1">
          {filteredInstruments.map((item) => {
            const isSelected = selectedSymbol === item.symbol;
            const sched = pairSchedules[item.symbol];
            const countdown = sched?.next_scan_seconds ?? sched?.seconds_remaining ?? 60;
            const q = quotes[item.symbol] || quotes[item.symbol.replace("#", "")];
            const color = getAssetClassColor(item.assetClass);
            const openState = isMarketOpen(item.symbol);

            return (
              <button
                key={item.symbol}
                onClick={() => onSelectSymbol(item.symbol)}
                className={`w-full p-2 rounded-lg text-left transition flex items-center justify-between group ${
                  isSelected
                    ? "bg-cyan-950/40 border border-cyan-500/50 shadow-[0_0_12px_rgba(6,182,212,0.15)]"
                    : "hover:bg-slate-800/40 border border-transparent"
                }`}
              >
                <div>
                  <div className="flex items-center gap-1.5">
                    <span
                      className={`w-1.5 h-1.5 rounded-full ${
                        openState ? "bg-emerald-400" : "bg-slate-600"
                      }`}
                    />
                    <span className="font-bold text-slate-100 text-xs font-mono group-hover:text-cyan-300">
                      {item.symbol}
                    </span>
                    <span className={`text-[8px] px-1 py-0.2 rounded font-mono ${color.badge}`}>
                      {item.assetClass.slice(0, 3)}
                    </span>
                    {item.is24_7 && (
                      <span className="text-[8px] bg-purple-950 text-purple-300 border border-purple-800 px-1 rounded font-mono">
                        24/7
                      </span>
                    )}
                  </div>
                  <div className="text-[10px] text-slate-400 mt-0.5 truncate max-w-[130px]">
                    {item.name}
                  </div>

                  {q && q.bid > 0 ? (
                    <div className="flex items-center gap-1.5 mt-1 text-[10px] font-mono tabular-nums">
                      <span className="text-emerald-400 font-bold">{q.bid.toFixed(item.digits)}</span>
                      <span className="text-slate-600">/</span>
                      <span className="text-slate-200">{q.ask.toFixed(item.digits)}</span>
                      <span className="text-[9px] bg-slate-950 text-amber-400 px-1 rounded border border-amber-500/30">
                        {q.spread_points ?? item.defaultSpread} pt
                      </span>
                    </div>
                  ) : null}
                </div>

                <div className="text-right">
                  <div className="text-[10px] font-mono text-slate-400 flex items-center gap-1 justify-end tabular-nums">
                    <Clock className="w-2.5 h-2.5 text-slate-500" />
                    <span>{countdown}s</span>
                  </div>
                  <div className="text-[9px] text-cyan-400 mt-0.5 font-semibold font-mono">
                    {sched?.status || "MONITORING"}
                  </div>
                </div>
              </button>
            );
          })}
        </div>
      </div>

      {/* Center & Right Column: Chart + Dual Execution + Tables (9 cols) */}
      <div className="lg:col-span-9 flex flex-col gap-2.5 h-full overflow-hidden">
        {/* Top: Chart View Container */}
        <div className="flex-1 bg-[#0f1623] border border-slate-800/80 rounded-xl flex flex-col overflow-hidden relative shadow-lg">
          {/* Chart Header Bar */}
          <div className="px-3 py-1.5 border-b border-slate-800 bg-[#080c14] flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-3">
              <div className="flex items-center gap-2">
                <span className="font-bold text-slate-100 text-sm font-mono tracking-wide">
                  {selectedSymbol}
                </span>
                <span className="text-[10px] text-slate-400 font-mono">
                  {activeInst.name}
                </span>
              </div>

              {/* Timeframe Selector Matrix */}
              <div className="flex items-center gap-1 bg-slate-900 p-0.5 rounded border border-slate-800">
                {TIMEFRAMES.map((tf) => (
                  <button
                    key={tf}
                    onClick={() => onSelectTimeframe(tf)}
                    className={`px-2 py-0.5 text-[10px] font-semibold font-mono rounded transition ${
                      selectedTimeframe === tf
                        ? "bg-cyan-500 text-slate-950 font-bold shadow-sm"
                        : "text-slate-400 hover:text-slate-200"
                    }`}
                  >
                    {tf}
                  </button>
                ))}
              </div>
            </div>

            {/* Price-Action Overlays Info */}
            <div className="flex items-center gap-2 text-[10px] text-slate-400 font-mono">
              {overlays.pdh && (
                <span className="bg-slate-900 px-1.5 py-0.5 rounded border border-slate-800">
                  PDH: <strong className="text-slate-200">{formatSymbolPrice(selectedSymbol, overlays.pdh)}</strong>
                </span>
              )}
              {overlays.pdl && (
                <span className="bg-slate-900 px-1.5 py-0.5 rounded border border-slate-800">
                  PDL: <strong className="text-slate-200">{formatSymbolPrice(selectedSymbol, overlays.pdl)}</strong>
                </span>
              )}
              {safeArr(overlays.fvgs).length > 0 && (
                <span className="bg-cyan-950/60 text-cyan-400 px-1.5 py-0.5 rounded border border-cyan-800/40">
                  FVG: {safeArr(overlays.fvgs).length} Active
                </span>
              )}
              {activeQuote.spread_points !== undefined && (
                <span className="bg-amber-950/50 text-amber-400 px-1.5 py-0.5 rounded border border-amber-800/40 tabular-nums">
                  Spread: {activeQuote.spread_points} pts
                </span>
              )}
            </div>
          </div>

          {/* Chart Canvas */}
          <div className="flex-1 w-full h-full relative" ref={chartContainerRef}>
            {isLoadingChart && (
              <div className="absolute top-3 right-3 z-20 flex items-center gap-1.5 px-2.5 py-1 rounded-lg bg-slate-900/90 border border-slate-700 text-cyan-400 text-[11px] font-mono shadow-md">
                <Loader2 className="w-3.5 h-3.5 animate-spin" />
                <span>Loading {selectedSymbol} ({selectedTimeframe})...</span>
              </div>
            )}
            {(!isLoadingChart && (!isMt5Connected || chartStatus === "MT5_DISCONNECTED") && candleCount === 0) && (
              <div className="absolute inset-0 bg-black/80 backdrop-blur-xs flex flex-col items-center justify-center z-20 text-center p-6">
                <div className="w-12 h-12 rounded-full bg-rose-950/80 border border-rose-500/50 flex items-center justify-center mb-3 text-rose-400 shadow-[0_0_15px_rgba(244,63,94,0.3)]">
                  <Radio className="w-6 h-6 animate-pulse" />
                </div>
                <h3 className="text-sm font-bold text-white mb-1 font-mono">XM MT5 Terminal Disconnected</h3>
                <p className="text-slate-400 text-xs max-w-sm">
                  Candlestick feed is paused. Strictly zero mock or synthetic fallback candles are rendered.
                  Connect your XM MT5 profile in Settings to stream live institutional ticks.
                </p>
              </div>
            )}
            {(!isLoadingChart && isMt5Connected && (chartStatus === "NO_DATA" || chartStatus === "ERROR") && candleCount === 0) && (
              <div className="absolute inset-0 bg-black/75 backdrop-blur-xs flex flex-col items-center justify-center z-20 text-center p-6">
                <AlertCircle className="w-8 h-8 text-amber-400 mb-2" />
                <h3 className="text-sm font-bold text-white mb-1 font-mono">
                  No Historical Bars Returned for {selectedSymbol} ({selectedTimeframe})
                </h3>
                <p className="text-slate-400 text-xs max-w-sm">
                  Ensure {selectedSymbol} is enabled in MT5 Market Watch or switch timeframe to sync bars.
                </p>
              </div>
            )}
          </div>
        </div>

        {/* Bottom Panel: Dual Action Order Panel + Open Positions / Limits */}
        <div className="h-60 bg-[#0f1623] border border-slate-800/80 rounded-xl flex flex-col overflow-hidden shadow-lg">
          {/* Header Sub-Tabs */}
          <div className="px-3 py-1.5 border-b border-slate-800 bg-[#080c14] flex items-center justify-between text-xs font-bold text-slate-300">
            <div className="flex items-center gap-1.5">
              <button
                onClick={() => setBottomTab("POSITIONS")}
                className={`flex items-center gap-1.5 px-3 py-1 rounded font-mono text-[11px] transition ${
                  bottomTab === "POSITIONS"
                    ? "bg-cyan-500/20 text-cyan-400 border border-cyan-500/40"
                    : "text-slate-400 hover:text-slate-200"
                }`}
              >
                <Layers className="w-3.5 h-3.5" />
                <span>Open Positions ({openPositions.length})</span>
              </button>

              <button
                onClick={() => setBottomTab("LIMITS")}
                className={`flex items-center gap-1.5 px-3 py-1 rounded font-mono text-[11px] transition ${
                  bottomTab === "LIMITS"
                    ? "bg-amber-500/20 text-amber-400 border border-amber-500/40"
                    : "text-slate-400 hover:text-slate-200"
                }`}
              >
                <Clock className="w-3.5 h-3.5" />
                <span>Resting Limits ({pendingOrders.length})</span>
              </button>

              <button
                onClick={() => setBottomTab("COPILOT")}
                className={`flex items-center gap-1.5 px-3 py-1 rounded font-mono text-[11px] transition ${
                  bottomTab === "COPILOT"
                    ? "bg-purple-500/20 text-purple-300 border border-purple-500/40"
                    : "text-slate-400 hover:text-slate-200"
                }`}
              >
                <CheckCircle2 className="w-3.5 h-3.5" />
                <span>Copilot Staged ({plannedTrades.length})</span>
              </button>

              <button
                onClick={() => setBottomTab("M15_TARGETS")}
                className={`flex items-center gap-1.5 px-3 py-1 rounded font-mono text-[11px] transition ${
                  bottomTab === "M15_TARGETS"
                    ? "bg-indigo-500/20 text-indigo-300 border border-indigo-500/40"
                    : "text-slate-400 hover:text-slate-200"
                }`}
              >
                <span>M15 Targets &amp; HTF</span>
              </button>

              <button
                onClick={() => setBottomTab("EXECUTE")}
                className={`flex items-center gap-1.5 px-3 py-1 rounded font-mono text-[11px] transition ${
                  bottomTab === "EXECUTE"
                    ? "bg-emerald-500/20 text-emerald-400 border border-emerald-500/40"
                    : "text-slate-400 hover:text-slate-200"
                }`}
              >
                <DollarSign className="w-3.5 h-3.5" />
                <span>Manual Order Execution</span>
              </button>
            </div>

            <div className="flex items-center gap-2">
              <PnlEpochBar
                openPositionsCount={openPositions.length}
                openSymbols={openPositions.map((p) => p.symbol)}
                liveEquity={equity}
              />
              <span className="hidden xl:flex items-center gap-1.5 text-[10px] font-mono font-bold text-emerald-400 bg-emerald-950/60 px-2 py-0.5 rounded border border-emerald-800/60">
                <span className="w-1.5 h-1.5 rounded-full bg-emerald-400 animate-ping" />
                <span>PURE AUTO & LIMIT CAPABLE</span>
              </span>
            </div>
          </div>

          {/* Body Content */}
          <div className="flex-1 overflow-y-auto p-2.5">
            {bottomTab === "M15_TARGETS" ? (
              <div className="space-y-2.5 text-xs font-mono">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex items-center gap-2">
                    <span className="text-slate-400">HTF Consensus (H4/H2/H1):</span>
                    <span className="px-2 py-0.5 rounded bg-indigo-950/70 border border-indigo-500/40 text-indigo-200 font-bold">
                      {m15TargetsData?.htf_bias_consensus?.consensus || "NEUTRAL"}
                    </span>
                    {m15TargetsData?.htf_bias_consensus?.per_tf && (
                      <span className="text-[11px] text-slate-400">
                        H4:{m15TargetsData.htf_bias_consensus.per_tf.H4} · H2:{m15TargetsData.htf_bias_consensus.per_tf.H2} · H1:{m15TargetsData.htf_bias_consensus.per_tf.H1}
                      </span>
                    )}
                  </div>
                  <div className="flex items-center gap-1.5">
                    {(["BUY", "SELL"] as const).map((d) => (
                      <button
                        key={d}
                        onClick={() => setM15Dir(d)}
                        className={`px-2 py-0.5 rounded text-[10px] font-bold ${
                          m15Dir === d ? "bg-cyan-600 text-slate-950" : "bg-slate-800 text-slate-300"
                        }`}
                      >
                        {d}
                      </button>
                    ))}
                    {(["SCALP", "SWING"] as const).map((m) => (
                      <button
                        key={m}
                        onClick={() => setM15Mode(m)}
                        className={`px-2 py-0.5 rounded text-[10px] font-bold ${
                          m15Mode === m ? "bg-indigo-600 text-white" : "bg-slate-800 text-slate-300"
                        }`}
                      >
                        {m}
                      </button>
                    ))}
                  </div>
                </div>
                {loadingM15Targets ? (
                  <div className="text-slate-400 py-4">Computing M15 swing candidates...</div>
                ) : m15TargetsData?.targets && m15TargetsData.targets.valid_target !== false ? (
                  <div className="grid grid-cols-1 md:grid-cols-3 gap-2">
                    <div className="p-2 rounded bg-[#080c14] border border-slate-800">
                      <div className="text-[10px] text-slate-400">CANDIDATE SL</div>
                      <div className="text-rose-400 font-bold">{m15TargetsData.targets.candidate_sl ?? "-"}</div>
                      <div className="text-[10px] text-slate-400 truncate" title={m15TargetsData.targets.sl_source}>
                        Source: {m15TargetsData.targets.sl_source || "M15"}
                      </div>
                    </div>
                    <div className="p-2 rounded bg-[#080c14] border border-slate-800">
                      <div className="text-[10px] text-slate-400">CANDIDATE TP1 ({m15TargetsData.targets.tp1_rr ?? 0}R)</div>
                      <div className="text-emerald-400 font-bold">{m15TargetsData.targets.candidate_tp1 ?? "-"}</div>
                      <div className="text-[10px] text-slate-400 truncate" title={m15TargetsData.targets.tp1_source}>
                        Source: {m15TargetsData.targets.tp1_source || "M15 Swing"}
                      </div>
                    </div>
                    <div className="p-2 rounded bg-[#080c14] border border-slate-800">
                      <div className="text-[10px] text-slate-400">CANDIDATE TP2 ({m15TargetsData.targets.tp2_rr ?? 0}R)</div>
                      <div className="text-cyan-400 font-bold">{m15TargetsData.targets.candidate_tp2 ?? "-"}</div>
                      <div className="text-[10px] text-slate-400 truncate" title={m15TargetsData.targets.tp2_source}>
                        Source: {m15TargetsData.targets.tp2_source || "M15 Swing"}
                      </div>
                    </div>
                  </div>
                ) : (
                  <div className="text-slate-400 py-4">
                    {m15TargetsData?.targets?.rejection_reason || "Connect MT5 to inspect live M15 structural targets."}
                  </div>
                )}
              </div>
            ) : bottomTab === "EXECUTE" ? (
              /* DUAL ACTION EXECUTION PANEL */
              <div className="grid grid-cols-1 md:grid-cols-12 gap-3 h-full">
                {/* Left: Input Parameters (5 cols) */}
                <div className="md:col-span-5 bg-[#080c14] border border-slate-800 rounded-lg p-2.5 flex flex-col justify-between text-xs font-mono">
                  <div className="space-y-2">
                    {/* Volume Input + Quick Steppers */}
                    <div>
                      <div className="flex justify-between items-center text-slate-400 text-[10px] mb-1">
                        <span>VOLUME (LOTS)</span>
                        <span className="text-cyan-400">Step: 0.01</span>
                      </div>
                      <div className="flex items-center gap-1">
                        <button
                          type="button"
                          onClick={() => setOrderLots((prev) => Math.max(0.01, +(prev - 0.01).toFixed(2)))}
                          className="px-2 py-1 bg-slate-800 hover:bg-slate-700 rounded text-slate-300 font-bold"
                        >
                          -
                        </button>
                        <input
                          type="number"
                          step="0.01"
                          min="0.01"
                          max="100.0"
                          value={orderLots}
                          onChange={(e) => setOrderLots(Math.max(0.01, parseFloat(e.target.value) || 0.01))}
                          className="flex-1 bg-slate-900 border border-slate-700 rounded px-2 py-1 text-center text-white font-bold tabular-nums"
                        />
                        <button
                          type="button"
                          onClick={() => setOrderLots((prev) => +(prev + 0.01).toFixed(2))}
                          className="px-2 py-1 bg-slate-800 hover:bg-slate-700 rounded text-slate-300 font-bold"
                        >
                          +
                        </button>
                      </div>
                      <div className="flex items-center gap-1 mt-1">
                        {[0.01, 0.02, 0.05, 0.1, 0.5].map((preset) => (
                          <button
                            key={preset}
                            type="button"
                            onClick={() => setOrderLots(preset)}
                            className={`flex-1 text-[9px] py-0.5 rounded transition ${
                              orderLots === preset ? "bg-cyan-500 text-slate-950 font-bold" : "bg-slate-900 text-slate-400 hover:bg-slate-800"
                            }`}
                          >
                            {preset}
                          </button>
                        ))}
                      </div>
                    </div>

                    {/* Hard SL & TP Inputs with Exact Decimal Precision */}
                    <div className="grid grid-cols-2 gap-2">
                      <div>
                        <label className="text-[10px] text-rose-400 font-bold block mb-0.5">
                          STOP LOSS (HARD)
                        </label>
                        <input
                          type="number"
                          step={1 / Math.pow(10, activeInst.digits)}
                          value={slPrice}
                          onChange={(e) => setSlPrice(e.target.value)}
                          placeholder={`SL (${activeInst.digits} dec)`}
                          className="w-full bg-slate-900 border border-rose-500/40 rounded px-2 py-1 text-rose-300 text-xs font-mono tabular-nums focus:outline-none focus:border-rose-400"
                        />
                      </div>
                      <div>
                        <label className="text-[10px] text-emerald-400 font-bold block mb-0.5">
                          TAKE PROFIT (OPT)
                        </label>
                        <input
                          type="number"
                          step={1 / Math.pow(10, activeInst.digits)}
                          value={tpPrice}
                          onChange={(e) => setTpPrice(e.target.value)}
                          placeholder={`TP (${activeInst.digits} dec)`}
                          className="w-full bg-slate-900 border border-emerald-500/40 rounded px-2 py-1 text-emerald-300 text-xs font-mono tabular-nums focus:outline-none focus:border-emerald-400"
                        />
                      </div>
                    </div>
                  </div>

                  {/* Real-time Margin & Risk Preview */}
                  <div className="pt-2 border-t border-slate-800/80 flex items-center justify-between text-[10px] text-slate-400">
                    <div>
                      <span>Margin: </span>
                      <strong className="text-white tabular-nums">{fmtUsd(estMarginUsd)}</strong>
                      <span className="text-slate-500"> ({marginPctOfEquity.toFixed(1)}%)</span>
                    </div>
                    <div>
                      <span>Risk: </span>
                      <strong className="text-rose-400 tabular-nums">{fmtUsd(estRiskUsd)}</strong>
                      <span className="text-slate-500"> ({riskPctOfEquity.toFixed(1)}%)</span>
                    </div>
                  </div>
                </div>

                {/* Right: Dual Action Buttons (SELL vs BUY) (7 cols) */}
                <div className="md:col-span-7 grid grid-cols-2 gap-3">
                  {/* SELL BUTTON CARD */}
                  <button
                    type="button"
                    disabled={isExecuting || !isMt5Connected}
                    onClick={() => handleExecuteOrder("SELL")}
                    className="bg-[#180e14] hover:bg-[#22121c] border border-rose-500/40 hover:border-rose-500 rounded-xl p-3 flex flex-col justify-between text-left transition group disabled:opacity-50 disabled:pointer-events-none shadow-md shadow-rose-950/30"
                  >
                    <div>
                      <div className="flex items-center justify-between">
                        <span className="font-bold text-rose-400 text-xs font-mono flex items-center gap-1">
                          <ArrowDownRight className="w-4 h-4" />
                          <span>SELL / SHORT</span>
                        </span>
                        <span className="text-[9px] bg-rose-950 text-rose-300 px-1.5 py-0.2 rounded border border-rose-800/40 font-mono">
                          BID
                        </span>
                      </div>
                      <div className="text-[10px] text-slate-400 mt-1 font-mono">{selectedSymbol}</div>
                    </div>

                    <div className="my-2">
                      <div className="text-xl font-bold font-mono text-rose-400 tabular-nums tracking-wide">
                        {activeQuote.bid > 0 ? activeQuote.bid.toFixed(activeInst.digits) : "-"}
                      </div>
                      <div className="text-[10px] text-slate-500 font-mono">
                        Instant Market Fill · SL Protected
                      </div>
                    </div>

                    <div className="w-full py-1.5 bg-rose-600 group-hover:bg-rose-500 text-white font-bold rounded-lg text-center text-xs font-mono flex items-center justify-center gap-1.5">
                      {isExecuting ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <span>EXECUTE SELL</span>}
                    </div>
                  </button>

                  {/* BUY BUTTON CARD */}
                  <button
                    type="button"
                    disabled={isExecuting || !isMt5Connected}
                    onClick={() => handleExecuteOrder("BUY")}
                    className="bg-[#0e1814] hover:bg-[#12221c] border border-emerald-500/40 hover:border-emerald-500 rounded-xl p-3 flex flex-col justify-between text-left transition group disabled:opacity-50 disabled:pointer-events-none shadow-md shadow-emerald-950/30"
                  >
                    <div>
                      <div className="flex items-center justify-between">
                        <span className="font-bold text-emerald-400 text-xs font-mono flex items-center gap-1">
                          <ArrowUpRight className="w-4 h-4" />
                          <span>BUY / LONG</span>
                        </span>
                        <span className="text-[9px] bg-emerald-950 text-emerald-300 px-1.5 py-0.2 rounded border border-emerald-800/40 font-mono">
                          ASK
                        </span>
                      </div>
                      <div className="text-[10px] text-slate-400 mt-1 font-mono">{selectedSymbol}</div>
                    </div>

                    <div className="my-2">
                      <div className="text-xl font-bold font-mono text-emerald-400 tabular-nums tracking-wide">
                        {activeQuote.ask > 0 ? activeQuote.ask.toFixed(activeInst.digits) : "-"}
                      </div>
                      <div className="text-[10px] text-slate-500 font-mono">
                        Instant Market Fill · SL Protected
                      </div>
                    </div>

                    <div className="w-full py-1.5 bg-emerald-600 group-hover:bg-emerald-500 text-white font-bold rounded-lg text-center text-xs font-mono flex items-center justify-center gap-1.5">
                      {isExecuting ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <span>EXECUTE BUY</span>}
                    </div>
                  </button>
                </div>
              </div>
            ) : bottomTab === "POSITIONS" ? (
              /* OPEN POSITIONS TABLE WITH 1-CLICK CLOSE */
              openPositions.length === 0 ? (
                <div className="h-full flex items-center justify-center text-slate-500 text-xs font-mono">
                  No active open positions on MT5 broker.
                </div>
              ) : (
                <table className="w-full text-left text-xs text-slate-300 font-mono">
                  <thead>
                    <tr className="border-b border-slate-800 text-[10px] text-slate-500 uppercase sticky top-0 bg-[#0f1623]">
                      <th className="pb-1.5">Ticket</th>
                      <th className="pb-1.5">Symbol</th>
                      <th className="pb-1.5">Type</th>
                      <th className="pb-1.5">Vol</th>
                      <th className="pb-1.5">Open / Cur</th>
                      <th className="pb-1.5">SL / TP</th>
                      <th className="pb-1.5">R / Peak HWM</th>
                      <th className="pb-1.5">Active SL Floor</th>
                      <th className="pb-1.5">Reversal Watch</th>
                      <th className="pb-1.5 text-right">PnL (USD)</th>
                      <th className="pb-1.5 text-right">1-Click Controls</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-800/40">
                    {openPositions.map((pos) => {
                      const isBuy = pos.type === 0 || String(pos.type).toUpperCase() === "BUY";
                      const inst = getInstrument(pos.symbol);
                      const color = getAssetClassColor(inst.assetClass);
                      const noSl = !pos.sl || pos.sl <= 0;
                      const curR = pos.current_r ?? 0;
                      const peakR = pos.peak_r ?? Math.max(0, curR);
                      const slFloor = pos.sl_floor_label || (noSl ? "NO SL" : "Initial SL");
                      const revWatch = pos.reversal_watch || (noSl ? "Unprotected" : "Trend Intact");
                      const revBadge =
                        revWatch === "Reversal Warning"
                          ? "🟠 Reversal Warning"
                          : revWatch === "Approaching TP1"
                          ? "🟡 Approaching TP1"
                          : "🟢 Trend Intact";
                      const busy = closingTicket === pos.ticket;

                      return (
                        <tr key={pos.ticket} className="hover:bg-slate-900/50 transition">
                          <td className="py-1.5 text-slate-400">#{pos.ticket}</td>
                          <td className="py-1.5">
                            <span className="font-bold text-white mr-1">{pos.symbol}</span>
                            <span className={`text-[8px] px-1 py-0.2 rounded font-mono ${color.badge}`}>
                              {inst.assetClass.slice(0, 3)}
                            </span>
                          </td>
                          <td className="py-1.5">
                            <span
                              className={`px-1.5 py-0.5 rounded text-[10px] font-bold ${
                                isBuy
                                  ? "bg-emerald-950 text-emerald-400 border border-emerald-800/60"
                                  : "bg-rose-950 text-rose-400 border border-rose-800/60"
                              }`}
                            >
                              {isBuy ? "BUY" : "SELL"}
                            </span>
                          </td>
                          <td className="py-1.5 tabular-nums">{fmtLots(pos.volume)}</td>
                          <td className="py-1.5 tabular-nums text-[11px]">
                            <div className="text-slate-300">{formatSymbolPrice(pos.symbol, pos.price_open)}</div>
                            <div className="text-cyan-300">{formatSymbolPrice(pos.symbol, pos.price_current)}</div>
                          </td>
                          <td className="py-1.5 tabular-nums text-[11px]">
                            <div className="text-rose-400">{noSl ? "0.00" : formatSymbolPrice(pos.symbol, pos.sl)}</div>
                            <div className="text-emerald-400">{formatSymbolPrice(pos.symbol, pos.tp)}</div>
                          </td>
                          <td className="py-1.5 tabular-nums text-[11px]">
                            <span className={curR >= 0 ? "text-emerald-400 font-bold" : "text-rose-400 font-bold"}>
                              {curR >= 0 ? `+${curR.toFixed(2)}R` : `${curR.toFixed(2)}R`}
                            </span>
                            <span className="text-slate-500 text-[10px] block">
                              Peak +{peakR.toFixed(2)}R
                            </span>
                          </td>
                          <td className="py-1.5">
                            {noSl ? (
                              <div className="flex flex-col gap-1">
                                <span className="px-1.5 py-0.5 rounded text-[9px] font-bold bg-rose-950/80 text-rose-300 border border-rose-500/50 animate-pulse w-fit">
                                  ⚠️ UNPROTECTED · NO SL
                                </span>
                                <button
                                  disabled={busy}
                                  onClick={() => handlePositionOverride(pos.ticket, "ATTACH_ATR")}
                                  className="px-1.5 py-0.5 bg-amber-600/80 hover:bg-amber-500 text-white rounded text-[9px] font-bold w-fit disabled:opacity-50"
                                >
                                  Attach 1.5x ATR SL
                                </button>
                              </div>
                            ) : (
                              <span
                                className={`px-1.5 py-0.5 rounded text-[9px] font-bold border ${
                                  slFloor.includes("70% BANKED") || slFloor.includes("TRAILING")
                                    ? "bg-purple-950/70 text-purple-300 border-purple-700/60"
                                    : slFloor.includes("+0.")
                                    ? "bg-emerald-950/60 text-emerald-300 border-emerald-700/50"
                                    : slFloor.includes("BE")
                                    ? "bg-cyan-950/60 text-cyan-300 border-cyan-700/50"
                                    : "bg-slate-900 text-slate-300 border-slate-700/60"
                                }`}
                              >
                                {slFloor}
                              </span>
                            )}
                          </td>
                          <td className="py-1.5 text-[10px]">
                            <span className="px-1.5 py-0.5 rounded bg-slate-900 border border-slate-800 text-slate-200 whitespace-nowrap">
                              {revBadge}
                            </span>
                          </td>
                          <td
                            className={`py-1.5 text-right font-bold tabular-nums ${
                              pos.profit >= 0 ? "text-emerald-400" : "text-rose-400"
                            }`}
                          >
                            {fmtUsd(pos.profit, true)}
                          </td>
                          <td className="py-1.5 text-right">
                            <div className="inline-flex items-center gap-1 flex-wrap justify-end">
                              <button
                                disabled={busy}
                                onClick={() => handlePositionOverride(pos.ticket, "BE")}
                                title="Move SL to Breakeven"
                                className="px-1.5 py-0.5 bg-slate-800 hover:bg-cyan-700 text-cyan-300 hover:text-white rounded text-[9px] font-bold transition disabled:opacity-50"
                              >
                                BE
                              </button>
                              <button
                                disabled={busy}
                                onClick={() => handlePositionOverride(pos.ticket, "LOCK_05R")}
                                title="Lock +0.5R Profit"
                                className="px-1.5 py-0.5 bg-slate-800 hover:bg-emerald-700 text-emerald-300 hover:text-white rounded text-[9px] font-bold transition disabled:opacity-50"
                              >
                                +0.5R
                              </button>
                              <button
                                disabled={busy || pos.volume < 0.02}
                                onClick={() => handlePositionOverride(pos.ticket, "PARTIAL_50")}
                                title={
                                  pos.volume < 0.02
                                    ? `Volume ${pos.volume} too small to split 50% (min 0.02 lots)`
                                    : "Close 50% Volume"
                                }
                                className="px-1.5 py-0.5 bg-slate-800 hover:bg-amber-700 text-amber-300 hover:text-white rounded text-[9px] font-bold transition disabled:opacity-40 disabled:cursor-not-allowed"
                              >
                                50%
                              </button>
                              <button
                                disabled={busy}
                                onClick={() => handleClosePosition(pos.ticket)}
                                className="px-1.5 py-0.5 bg-rose-600/80 hover:bg-rose-600 text-white rounded text-[9px] font-bold transition disabled:opacity-50"
                              >
                                {busy ? "..." : "Close"}
                              </button>
                            </div>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              )
            ) : bottomTab === "COPILOT" ? (
              /* STAGED COPILOT APPROVAL QUEUE */
              plannedTrades.length === 0 ? (
                <div className="h-full flex items-center justify-center text-slate-500 text-xs font-mono">
                  No staged Copilot trade setups waiting for approval. Switch mode to COPILOT to review AI setups before dispatch.
                </div>
              ) : (
                <table className="w-full text-left text-xs text-slate-300 font-mono">
                  <thead>
                    <tr className="border-b border-slate-800 text-[10px] text-slate-500 uppercase sticky top-0 bg-[#0f1623]">
                      <th className="pb-1.5">ID</th>
                      <th className="pb-1.5">Symbol</th>
                      <th className="pb-1.5">Mode / Dir</th>
                      <th className="pb-1.5">Lots</th>
                      <th className="pb-1.5">Entry</th>
                      <th className="pb-1.5">SL / TP1 / TP2</th>
                      <th className="pb-1.5">Staged At</th>
                      <th className="pb-1.5 text-right">Action</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-800/40">
                    {plannedTrades.map((pt) => {
                      const isBuy = pt.direction === "BUY";
                      const busy = copilotBusyId === pt.id;
                      return (
                        <tr key={pt.id} className="hover:bg-slate-900/50 transition">
                          <td className="py-1.5 text-slate-400">#{pt.id}</td>
                          <td className="py-1.5 font-bold text-white">{pt.symbol}</td>
                          <td className="py-1.5">
                            <span className="text-[10px] text-slate-400 mr-1.5">{pt.mode}</span>
                            <span
                              className={`px-1.5 py-0.5 rounded text-[10px] font-bold ${
                                isBuy
                                  ? "bg-emerald-950 text-emerald-400 border border-emerald-800/60"
                                  : "bg-rose-950 text-rose-400 border border-rose-800/60"
                              }`}
                            >
                              {pt.direction}
                            </span>
                          </td>
                          <td className="py-1.5 tabular-nums">{fmtLots(pt.lots)}</td>
                          <td className="py-1.5 tabular-nums text-white">{formatSymbolPrice(pt.symbol, pt.entry_price)}</td>
                          <td className="py-1.5 tabular-nums text-[11px]">
                            <span className="text-rose-400">{formatSymbolPrice(pt.symbol, pt.sl)}</span>
                            <span className="text-slate-600 mx-1">/</span>
                            <span className="text-cyan-300">{formatSymbolPrice(pt.symbol, pt.tp1)}</span>
                            <span className="text-slate-600 mx-1">/</span>
                            <span className="text-emerald-400">{formatSymbolPrice(pt.symbol, pt.tp2)}</span>
                          </td>
                          <td className="py-1.5 text-[10px] text-slate-400">{pt.opened_at_ist || "-"}</td>
                          <td className="py-1.5 text-right">
                            <div className="inline-flex items-center gap-1.5">
                              <button
                                disabled={busy || !onApproveCopilot}
                                onClick={async () => {
                                  if (!onApproveCopilot) return;
                                  setCopilotBusyId(pt.id);
                                  try {
                                    const res = await onApproveCopilot(pt.id);
                                    toast.success("Copilot Approved", res?.message || `Executed staged #${pt.id}`);
                                  } catch (e: any) {
                                    toast.error("Approval Failed", e?.message || String(e));
                                  } finally {
                                    setCopilotBusyId(null);
                                  }
                                }}
                                className="px-2 py-0.5 bg-emerald-600 hover:bg-emerald-500 text-white rounded text-[10px] font-bold disabled:opacity-50"
                              >
                                Approve
                              </button>
                              <button
                                disabled={busy || !onRejectCopilot}
                                onClick={async () => {
                                  if (!onRejectCopilot) return;
                                  setCopilotBusyId(pt.id);
                                  try {
                                    const res = await onRejectCopilot(pt.id);
                                    toast.info("Copilot Rejected", res?.message || `Dismissed staged #${pt.id}`);
                                  } catch (e: any) {
                                    toast.error("Reject Failed", e?.message || String(e));
                                  } finally {
                                    setCopilotBusyId(null);
                                  }
                                }}
                                className="px-2 py-0.5 bg-rose-700/80 hover:bg-rose-600 text-white rounded text-[10px] font-bold disabled:opacity-50"
                              >
                                Reject
                              </button>
                            </div>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              )
            ) : (
              /* RESTING LIMIT ORDERS TABLE */
              pendingOrders.length === 0 ? (
                <div className="h-full flex items-center justify-center text-slate-500 text-xs font-mono">
                  No resting limit orders on MT5 broker.
                </div>
              ) : (
                <table className="w-full text-left text-xs text-slate-300 font-mono">
                  <thead>
                    <tr className="border-b border-slate-800 text-[10px] text-slate-500 uppercase sticky top-0 bg-[#0f1623]">
                      <th className="pb-1.5">Ticket</th>
                      <th className="pb-1.5">Symbol</th>
                      <th className="pb-1.5">Order Type</th>
                      <th className="pb-1.5">Volume</th>
                      <th className="pb-1.5">Limit Price</th>
                      <th className="pb-1.5">Stop Loss</th>
                      <th className="pb-1.5">Take Profit</th>
                      <th className="pb-1.5">Comment</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-800/40">
                    {pendingOrders.map((ord) => (
                      <tr key={ord.ticket} className="hover:bg-slate-900/50 transition">
                        <td className="py-1.5 text-slate-400">#{ord.ticket}</td>
                        <td className="py-1.5 font-bold text-white">{ord.symbol}</td>
                        <td className="py-1.5">
                          <span className="px-1.5 py-0.5 rounded text-[10px] font-bold bg-amber-950/80 text-amber-300 border border-amber-800/60">
                            {ord.type_desc || String(ord.type || "LIMIT")}
                          </span>
                        </td>
                        <td className="py-1.5 tabular-nums">{fmtLots(ord.volume)}</td>
                        <td className="py-1.5 text-amber-300 font-bold tabular-nums">
                          {formatSymbolPrice(ord.symbol, ord.price_open)}
                        </td>
                        <td className="py-1.5 text-rose-400 tabular-nums">
                          {formatSymbolPrice(ord.symbol, ord.sl)}
                        </td>
                        <td className="py-1.5 text-emerald-400 tabular-nums">
                          {formatSymbolPrice(ord.symbol, ord.tp)}
                        </td>
                        <td className="py-1.5 text-slate-400 truncate max-w-[150px]">{ord.comment || "AUTO_LIMIT"}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )
            )}
          </div>
        </div>
      </div>
    </div>
  );
};
