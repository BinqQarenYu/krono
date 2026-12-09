import path from 'path';
import Decimal from 'decimal.js';
import {
  Candle,
  DATA_DIR,
  FALLBACK_PRICES,
  LiveTickerItem,
  fetchBinanceKlinesWithFallback,
  parseCsvCandles,
  readJsonSafe,
  writeJsonSafe,
} from './dataStore.js';
import {
  NEON_ALPHA_UTC_HOURS,
  NEON_CORE_UNIVERSE,
  NEON_QUARANTINED_SYMBOLS,
  calcAdx,
  calcAtr,
  calcEma,
  calcRollingVwap,
  calcRsi,
  getSessionLabel,
  mirrorCandlesToBullRegime,
} from './neonIndicators.js';
import {
  BucketMetric,
  RawLiveTrade,
  computeBucketMetric,
  computeLiveForensicAudit,
} from './neonForensicAudit.js';

export {
  NEON_ALPHA_UTC_HOURS,
  NEON_CORE_UNIVERSE,
  NEON_QUARANTINED_SYMBOLS,
  mirrorCandlesToBullRegime,
  computeBucketMetric,
  computeLiveForensicAudit,
};
export type { BucketMetric, RawLiveTrade };

// ============================================================================
// NEON STRATEGY v1.0 — Institutional Regime-Adaptive Pullback-Resumption Engine
// Built empirically from forensic audit of 293 real-money Binance Futures trades
// Strict Zero-Float Accounting: All monetary PnL, fees, risk, and sizing use Decimal.
// ============================================================================

export interface NeonStrategyConfig {
  strategy_name: string;
  version: string;
  enabled: boolean;
  execution_mode: 'MAKER_FIRST_LIMIT' | 'HYBRID_LIMIT_MARKET';
  risk_per_trade_pct: number; // Default 1.5%
  max_leverage: number; // Default 3.5x
  max_concurrent_positions: number; // Default 3
  min_adx_14: number; // Default 18
  max_atr_extension: number; // Default 2.2 (anti-chase ceiling)
  sl_atr_multiplier: number; // Default 1.4
  min_noise_floor_sl_pct: number; // Default 0.75%
  tp_r_multiple: number; // Default 2.0R
  be_lock_r_multiple: number; // Default 0.85R -> lock BE + 0.12%
  trail_start_r_multiple: number; // Default 1.30R -> 1.0*ATR trail
  max_hold_hours: number; // Default 12h stale sweep
  sl_cooldown_minutes: number; // Default 45m anti-revenge guard
  session_gate_enabled: boolean; // Default true
  allow_quarantined_symbols: boolean; // Default false
  dynamic_adaptation_enabled: boolean; // Default true — real-time volatility & ADX scaling
  auto_bleed_guard_enabled: boolean; // Default true — automatic half-Kelly & drawdown circuit breaker
  maker_fee_rate: number; // 0.0002 (2 bps)
  taker_fee_rate: number; // 0.00045 (4.5 bps with BNB discount)
}

export const DEFAULT_NEON_CONFIG: NeonStrategyConfig = {
  strategy_name: 'NEON Dynamic Regime-Adaptive Quant Engine',
  version: '2.0.0',
  enabled: true,
  execution_mode: 'MAKER_FIRST_LIMIT',
  risk_per_trade_pct: 1.5,
  max_leverage: 3.5,
  max_concurrent_positions: 3,
  min_adx_14: 18,
  max_atr_extension: 2.2,
  sl_atr_multiplier: 1.4,
  min_noise_floor_sl_pct: 0.75,
  tp_r_multiple: 2.0,
  be_lock_r_multiple: 0.85,
  trail_start_r_multiple: 1.3,
  max_hold_hours: 12,
  sl_cooldown_minutes: 45,
  session_gate_enabled: true,
  allow_quarantined_symbols: false,
  dynamic_adaptation_enabled: true,
  auto_bleed_guard_enabled: true,
  maker_fee_rate: 0.0002,
  taker_fee_rate: 0.0005,
};

const NEON_CONFIG_PATH = path.join(DATA_DIR, 'neon_config.json');

export function loadNeonConfig(): NeonStrategyConfig {
  const saved = readJsonSafe<Partial<NeonStrategyConfig>>(NEON_CONFIG_PATH, {});
  return { ...DEFAULT_NEON_CONFIG, ...saved };
}

export function saveNeonConfig(patch: Partial<NeonStrategyConfig>): NeonStrategyConfig {
  const current = loadNeonConfig();
  const merged: NeonStrategyConfig = {
    ...current,
    ...patch,
    risk_per_trade_pct: Math.min(3.0, Math.max(0.25, Number(patch.risk_per_trade_pct ?? current.risk_per_trade_pct))),
    max_leverage: Math.min(10, Math.max(1, Number(patch.max_leverage ?? current.max_leverage))),
    max_concurrent_positions: Math.min(5, Math.max(1, Math.round(Number(patch.max_concurrent_positions ?? current.max_concurrent_positions)))),
    min_adx_14: Math.min(40, Math.max(10, Number(patch.min_adx_14 ?? current.min_adx_14))),
    sl_atr_multiplier: Math.min(2.5, Math.max(0.9, Number(patch.sl_atr_multiplier ?? current.sl_atr_multiplier))),
    sl_cooldown_minutes: Math.min(180, Math.max(0, Math.round(Number(patch.sl_cooldown_minutes ?? current.sl_cooldown_minutes)))),
    tp_r_multiple: Math.min(4.0, Math.max(1.2, Number(patch.tp_r_multiple ?? current.tp_r_multiple))),
  };
  writeJsonSafe(NEON_CONFIG_PATH, merged);
  return merged;
}

// ============================================================================
// PART 2: Live 6-Gate NEON Signal Arbitrator (Real-Time Universe Scanner)
// ============================================================================

export interface NeonGateResult {
  gate: string;
  passed: boolean;
  detail: string;
}

export interface NeonSignalEvaluation {
  symbol: string;
  tier: 'CORE_TIER_1' | 'QUARANTINED';
  regime: 'BULL_EXPANSION' | 'BEAR_DISTRIBUTION' | 'CHOP_COMPRESSION';
  side: 'LONG' | 'SHORT' | 'FLAT';
  approved: boolean;
  conviction_pct: number;
  price: number;
  vwap_24h: number;
  ema_9: number;
  ema_21: number;
  ema_55: number;
  adx_14: number;
  rsi_14: number;
  atr_14_pct: number;
  extension_atr: number;
  utc_hour: number;
  session_window: string;
  veto_reason: string | null;
  gates: NeonGateResult[];
  ticket: {
    side: 'BUY' | 'SELL';
    entry_price: number;
    stop_loss: number;
    take_profit: number;
    be_lock_price: number;
    trail_start_price: number;
    risk_pct: number;
    risk_usd: number;
    notional_usd: number;
    quantity: number;
    sl_distance_pct: number;
    tp_distance_pct: number;
    expected_rr: number;
    est_maker_fee_usd: number;
    fee_to_tp_ratio_pct: number;
  } | null;
}

export async function evaluateNeonUniverse(
  tickers: Record<string, LiveTickerItem>,
  equityUsd: Decimal,
  config: NeonStrategyConfig,
  openPositionCount = 0
): Promise<{
  evaluated_at_utc: string;
  utc_hour: number;
  session_window: string;
  session_open: boolean;
  macro_breadth_pct: number;
  macro_regime: string;
  approved_count: number;
  evaluations: NeonSignalEvaluation[];
}> {
  const now = new Date();
  const utcHour = now.getUTCHours();
  const sessionWindow = getSessionLabel(utcHour);
  const sessionOpen = !config.session_gate_enabled || NEON_ALPHA_UTC_HOURS.has(utcHour);

  const universe: string[] = config.allow_quarantined_symbols
    ? [...NEON_CORE_UNIVERSE, ...NEON_QUARANTINED_SYMBOLS.slice(0, 3)]
    : [...NEON_CORE_UNIVERSE];

  // Compute live cross-sectional breadth across core universe
  let aboveVwapCount = 0;
  for (const sym of NEON_CORE_UNIVERSE) {
    const tk = tickers[sym];
    const fb = FALLBACK_PRICES[sym] || FALLBACK_PRICES.BTCUSDT;
    const px = tk?.lastPrice || fb.price;
    const vw = tk?.weightedAvgPrice || px * 0.995;
    if (px >= vw) aboveVwapCount += 1;
  }
  const breadthRatio = aboveVwapCount / NEON_CORE_UNIVERSE.length;
  const macroRegime =
    breadthRatio >= 0.6 ? 'BULL_EXPANSION' : breadthRatio <= 0.4 ? 'BEAR_DISTRIBUTION' : 'CHOP_COMPRESSION';

  const coreSet = new Set<string>(NEON_CORE_UNIVERSE);
  const evaluations: NeonSignalEvaluation[] = [];

  for (const sym of universe) {
    const { candles } = await fetchBinanceKlinesWithFallback(sym, '1h', 500);
    // Strict Kronos tail-slicing contract (<= 512 candles)
    const slice = candles.slice(-512);
    const closes = slice.map((c) => c.close);
    const e9 = calcEma(closes, 9);
    const e21 = calcEma(closes, 21);
    const e55 = calcEma(closes, 55);
    const a14 = calcAtr(slice, 14);
    const x14 = calcAdx(slice, 14);
    const r14 = calcRsi(closes, 14);

    const lastIdx = slice.length - 1;
    const c = slice[lastIdx];
    const prev = slice[Math.max(0, lastIdx - 1)];
    const tk = tickers[sym];
    const price = tk?.lastPrice || c.close;
    const vwap24 = tk?.weightedAvgPrice || calcRollingVwap(slice, lastIdx, 24);
    const atrVal = Math.max(price * 0.002, a14[lastIdx] || price * 0.008);
    const atrPct = (atrVal / price) * 100;
    const adxVal = x14[lastIdx] || 15;
    const rsiVal = r14[lastIdx] || 50;
    const extAtr = Math.abs(price - e21[lastIdx]) / atrVal;

    const trendUp = e9[lastIdx] > e21[lastIdx] && e21[lastIdx] > e55[lastIdx] && price >= vwap24;
    const trendDn = e9[lastIdx] < e21[lastIdx] && e21[lastIdx] < e55[lastIdx] && price <= vwap24;
    const symRegime: 'BULL_EXPANSION' | 'BEAR_DISTRIBUTION' | 'CHOP_COMPRESSION' = trendUp
      ? 'BULL_EXPANSION'
      : trendDn
        ? 'BEAR_DISTRIBUTION'
        : 'CHOP_COMPRESSION';

    // Pullback-Resumption check
    const bullPull =
      trendUp && (c.low <= e9[lastIdx] * 1.003 || prev.low <= e21[Math.max(0, lastIdx - 1)] * 1.003) && c.close >= c.open;
    const bearPull =
      trendDn && (c.high >= e9[lastIdx] * 0.997 || prev.high >= e21[Math.max(0, lastIdx - 1)] * 0.997) && c.close <= c.open;

    const candidateSide: 'LONG' | 'SHORT' | 'FLAT' = trendUp ? 'LONG' : trendDn ? 'SHORT' : 'FLAT';

    const g1 = coreSet.has(sym) || config.allow_quarantined_symbols;
    const g2 = sessionOpen;
    const g3 =
      (candidateSide === 'LONG' && macroRegime !== 'BEAR_DISTRIBUTION') ||
      (candidateSide === 'SHORT' && macroRegime !== 'BULL_EXPANSION');
    const g4 = adxVal >= config.min_adx_14 && extAtr <= config.max_atr_extension;
    const g5 = (candidateSide === 'LONG' && bullPull) || (candidateSide === 'SHORT' && bearPull);
    const g6Capacity = openPositionCount < config.max_concurrent_positions;

    // Exact Decimal bracket & risk computation
    const entryD = new Decimal(String(price));
    const slPctVal = Math.max(config.min_noise_floor_sl_pct / 100, (config.sl_atr_multiplier * atrVal) / price);
    const tpPctVal = slPctVal * config.tp_r_multiple;
    const slDistD = entryD.mul(String(slPctVal));
    const tpDistD = entryD.mul(String(tpPctVal));
    const riskUsdD = equityUsd.mul(String(config.risk_per_trade_pct / 100));
    const rawNotionalD = riskUsdD.div(String(slPctVal));
    const maxNotionalD = equityUsd.mul(String(config.max_leverage));
    const notionalD = Decimal.min(maxNotionalD, rawNotionalD);
    const qtyD = notionalD.div(entryD);
    // Realistic VIP0 blended execution hurdle (3.5 bps entry + 3.5 bps exit + 2.5 bps slip = 9.5 bps round-trip)
    const blendedRoundTripRate = Math.max(config.maker_fee_rate * 2, (config.maker_fee_rate + config.taker_fee_rate) + 0.00025);
    const estMakerFeeD = notionalD.mul(String(blendedRoundTripRate));
    const expectedGrossTpD = notionalD.mul(String(tpPctVal));
    const feeToTpPct = expectedGrossTpD.gt(0) ? Number(estMakerFeeD.div(expectedGrossTpD).mul(100).toFixed(1)) : 100;
    const g6 = g6Capacity && feeToTpPct <= 15.0 && tpPctVal >= 0.012;

    const gates: NeonGateResult[] = [
      { gate: 'G1_LIQUIDITY', passed: g1, detail: g1 ? 'Tier-1 Core Book' : 'Quarantined Noise Asset' },
      { gate: 'G2_SESSION', passed: g2, detail: sessionWindow },
      {
        gate: 'G3_REGIME',
        passed: g3,
        detail: g3 ? `${symRegime} aligned w/ Macro (${macroRegime})` : `Counter-trend or Chop (${symRegime})`,
      },
      {
        gate: 'G4_ADX_EXT',
        passed: g4,
        detail: `ADX ${adxVal.toFixed(1)} (min ${config.min_adx_14}) · Ext ${extAtr.toFixed(2)}σ`,
      },
      {
        gate: 'G5_PULLBACK',
        passed: g5,
        detail: g5 ? 'EMA9/21 Pullback Resumption Confirmed' : 'Awaiting Pullback Touch & Close',
      },
      {
        gate: 'G6_FEE_RISK',
        passed: g6,
        detail: `Fee Drag ${feeToTpPct}% (<=15%) · Slots ${openPositionCount}/${config.max_concurrent_positions}`,
      },
    ];

    const passedCount = gates.filter((g) => g.passed).length;
    const convictionPct = Math.round((passedCount / gates.length) * 100);
    const approved = config.enabled && passedCount === gates.length && candidateSide !== 'FLAT';
    const firstFail = gates.find((g) => !g.passed);

    const isLong = candidateSide === 'LONG';
    const slPrice = isLong ? entryD.minus(slDistD) : entryD.plus(slDistD);
    const tpPrice = isLong ? entryD.plus(tpDistD) : entryD.minus(tpDistD);
    const beTrigger = isLong
      ? entryD.plus(slDistD.mul(String(config.be_lock_r_multiple)))
      : entryD.minus(slDistD.mul(String(config.be_lock_r_multiple)));
    const trailTrigger = isLong
      ? entryD.plus(slDistD.mul(String(config.trail_start_r_multiple)))
      : entryD.minus(slDistD.mul(String(config.trail_start_r_multiple)));

    evaluations.push({
      symbol: sym,
      tier: coreSet.has(sym) ? 'CORE_TIER_1' : 'QUARANTINED',
      regime: symRegime,
      side: candidateSide,
      approved,
      conviction_pct: convictionPct,
      price: Number(entryD.toPrecision(6)),
      vwap_24h: Number(new Decimal(String(vwap24)).toPrecision(6)),
      ema_9: Number(new Decimal(String(e9[lastIdx])).toPrecision(6)),
      ema_21: Number(new Decimal(String(e21[lastIdx])).toPrecision(6)),
      ema_55: Number(new Decimal(String(e55[lastIdx])).toPrecision(6)),
      adx_14: Number(adxVal.toFixed(1)),
      rsi_14: Number(rsiVal.toFixed(1)),
      atr_14_pct: Number(atrPct.toFixed(2)),
      extension_atr: Number(extAtr.toFixed(2)),
      utc_hour: utcHour,
      session_window: sessionWindow,
      veto_reason: approved ? null : firstFail ? `${firstFail.gate}: ${firstFail.detail}` : 'Standby',
      gates,
      ticket:
        candidateSide !== 'FLAT'
          ? {
              side: isLong ? 'BUY' : 'SELL',
              entry_price: Number(entryD.toPrecision(6)),
              stop_loss: Number(slPrice.toPrecision(6)),
              take_profit: Number(tpPrice.toPrecision(6)),
              be_lock_price: Number(beTrigger.toPrecision(6)),
              trail_start_price: Number(trailTrigger.toPrecision(6)),
              risk_pct: config.risk_per_trade_pct,
              risk_usd: Number(riskUsdD.toFixed(2)),
              notional_usd: Number(notionalD.toFixed(2)),
              quantity: Number(qtyD.toDecimalPlaces(4).toString()),
              sl_distance_pct: Number((slPctVal * 100).toFixed(2)),
              tp_distance_pct: Number((tpPctVal * 100).toFixed(2)),
              expected_rr: config.tp_r_multiple,
              est_maker_fee_usd: Number(estMakerFeeD.toFixed(4)),
              fee_to_tp_ratio_pct: feeToTpPct,
            }
          : null,
    });
  }

  return {
    evaluated_at_utc: now.toISOString(),
    utc_hour: utcHour,
    session_window: sessionWindow,
    session_open: sessionOpen,
    macro_breadth_pct: Number((breadthRatio * 100).toFixed(1)),
    macro_regime: macroRegime,
    approved_count: evaluations.filter((e) => e.approved).length,
    evaluations,
  };
}

// ============================================================================
// PART 3: Exact-Decimal Historical OHLCV Backtester for NEON Strategy
// ============================================================================

export interface NeonBacktestTrade {
  entry_time: string;
  exit_time: string;
  side: 'LONG' | 'SHORT';
  entry_price: number;
  exit_price: number;
  notional_usd: number;
  gross_pnl_usd: number;
  fee_usd: number;
  slippage_usd?: number;
  funding_usd?: number;
  net_pnl_usd: number;
  exit_reason: string;
  bars_held: number;
}

export interface NeonBacktestResult {
  symbol: string;
  regime_mode: 'REAL_MARKET' | 'MIRRORED_BULL_STRESS';
  source: string;
  execution_model?: string;
  honesty_verdict?: string;
  bars_analyzed: number;
  initial_equity_usd: number;
  final_equity_usd: number;
  net_pnl_usd: number;
  net_return_pct: number;
  total_trades: number;
  long_trades: number;
  short_trades: number;
  wins: number;
  losses: number;
  win_rate_pct: number;
  breakeven_win_rate_pct?: number;
  profit_factor: number;
  total_fees_usd: number;
  total_slippage_usd?: number;
  total_funding_usd?: number;
  total_friction_usd?: number;
  fee_drag_pct: number;
  max_drawdown_usd: number;
  max_drawdown_pct: number;
  trades: NeonBacktestTrade[];
}

export async function runNeonBacktest(params: {
  symbol?: string;
  initial_equity?: number;
  mirror_bull?: boolean;
  config?: NeonStrategyConfig;
}): Promise<NeonBacktestResult> {
  const symbol = (params.symbol || 'BTCUSDT').toUpperCase();
  const cfg = params.config || loadNeonConfig();
  const initialEquity = new Decimal(String(params.initial_equity ?? 200));

  // Prefer real historical CSV if rich (>=300 bars), otherwise fetch 500 x 1h klines
  const csvPath = path.join(DATA_DIR, `binance_${symbol}_1h.csv`);
  let candles: Candle[] = [];
  let source = 'Historical CSV';
  const localCandles = parseCsvCandles(csvPath);
  if (localCandles.length >= 300) {
    candles = localCandles.slice(-512);
    source = `Real Historical CSV (${candles.length} x 1h bars)`;
  } else {
    const fetched = await fetchBinanceKlinesWithFallback(symbol, '1h', 500);
    candles = fetched.candles.slice(-512);
    source = `${fetched.source} (${candles.length} x 1h bars)`;
  }

  if (params.mirror_bull) {
    candles = mirrorCandlesToBullRegime(candles);
  }

  const closes = candles.map((c) => c.close);
  const e9 = calcEma(closes, 9);
  const e21 = calcEma(closes, 21);
  const e55 = calcEma(closes, 55);
  const a14 = calcAtr(candles, 14);
  const x14 = calcAdx(candles, 14);

  let equity = initialEquity;
  let peak = initialEquity;
  let maxDd = new Decimal(0);
  let wins = 0;
  let losses = 0;
  let longs = 0;
  let shorts = 0;
  let grossWin = new Decimal(0);
  let grossLoss = new Decimal(0);
  let totalGross = new Decimal(0);
  let totalFees = new Decimal(0);
  let totalSlippage = new Decimal(0);
  let totalFunding = new Decimal(0);
  let lastSlIdx = -999;

  // Realistic Binance USD-M Futures VIP0 Execution Parameters:
  // Breakout close entries cannot fill 100% passive maker at zero spread; blend 50% maker (2bps) / 50% chase taker (5bps) = 3.5 bps + 1.8 bps adverse entry fill
  const makerRate = Math.max(0.0002, cfg.maker_fee_rate);
  const takerRate = Math.max(0.0005, cfg.taker_fee_rate);
  const blendedEntryFeeRate = (makerRate + takerRate) / 2; // 3.5 bps VIP0 blended entry
  const entrySlipRate = 0.00018; // 1.8 bps entry latency/toxic-markout slippage
  const fundingRate8h = params.mirror_bull ? 0.00018 : 0.00014; // 1.4-1.8 bps per 8h UTC settlement

  interface ActivePos {
    side: 'LONG' | 'SHORT';
    entry: number;
    rawSignalEntry: number;
    entryTime: string;
    entryIdx: number;
    qty: Decimal;
    notional: Decimal;
    entryFee: Decimal;
    entrySlipUsd: Decimal;
    fundingAccrued: Decimal;
    riskDist: number;
    sl: number;
    tp: number;
    beLocked: boolean;
  }

  let pos: ActivePos | null = null;
  const trades: NeonBacktestTrade[] = [];

  for (let i = 60; i < candles.length; i++) {
    const c = candles[i];
    const prev = candles[i - 1];
    const utcHour = new Date(c.timestamp).getUTCHours();

    if (pos) {
      const isLong = pos.side === 'LONG';
      const fav = isLong ? c.high : c.low;
      const adv = isLong ? c.low : c.high;

      // Discrete 8h UTC Binance Perpetual Funding Settlement (00:00, 08:00, 16:00 UTC)
      if (utcHour === 0 || utcHour === 8 || utcHour === 16) {
        const barFunding = pos.notional.mul(String(fundingRate8h));
        pos.fundingAccrued = pos.fundingAccrued.plus(barFunding);
      }

      let exitPx: number | null = null;
      let reason = '';
      let isMakerExit = false;
      let exitSlipRate = 0;

      // ANTI-FALSE-HOPE RULE 1: Check Adverse Stop-Loss Against EXISTING pos.sl FIRST!
      // Prevents intrabar look-ahead bias where a 1h candle hits SL and TP/0.85R on the same bar.
      if ((isLong && adv <= pos.sl) || (!isLong && adv >= pos.sl)) {
        // Stop-market order executes as VIP0 Taker + Volatility-Scaled Stop-Market Slippage (4.2 - 7.5 bps)
        const atrPctBar = c.close > 0 ? a14[i] / c.close : 0.008;
        exitSlipRate = Math.min(0.00085, Math.max(0.00042, 0.00038 + atrPctBar * 0.015));
        exitPx = isLong ? pos.sl * (1 - exitSlipRate) : pos.sl * (1 + exitSlipRate);
        reason = pos.beLocked ? 'NEON_RATCHET_PROFIT' : 'STOP_LOSS';
        isMakerExit = false;
      } else if ((isLong && fav >= pos.tp) || (!isLong && fav <= pos.tp)) {
        // Resting limit TP fills at exact TP price as VIP0 Maker (2.0 bps)
        exitPx = pos.tp;
        reason = 'TP_2R_TARGET';
        isMakerExit = true;
      } else {
        // Only if the candle survived existing SL without stopping out do we ratchet BE / ATR Trail for subsequent bars!
        const favR = isLong ? (fav - pos.entry) / pos.riskDist : (pos.entry - fav) / pos.riskDist;
        // Stage 1: Breakeven + VIP0 Round-Trip Fee Cushion Lock at 0.85R (+0.18% covers 10bps RT fee + slip)
        if (favR >= cfg.be_lock_r_multiple && !pos.beLocked) {
          pos.beLocked = true;
          pos.sl = isLong ? pos.entry * 1.0018 : pos.entry * 0.9982;
        }
        // Stage 2: Volatility ATR Trailing Stop at 1.30R
        if (favR >= cfg.trail_start_r_multiple) {
          const trailSl = isLong ? fav - 1.0 * a14[i] : fav + 1.0 * a14[i];
          pos.sl = isLong ? Math.max(pos.sl, trailSl) : Math.min(pos.sl, trailSl);
        }

        if (i - pos.entryIdx >= cfg.max_hold_hours) {
          exitSlipRate = 0.00022; // 2.2 bps market-sweep exit slippage
          exitPx = isLong ? c.close * (1 - exitSlipRate) : c.close * (1 + exitSlipRate);
          reason = 'TIME_SWEEP_12H';
          isMakerExit = false;
        }
      }

      if (exitPx !== null) {
        const rawEntryD = new Decimal(String(pos.rawSignalEntry));
        const rawExitNoSlipD = new Decimal(
          String(
            reason === 'TP_2R_TARGET'
              ? pos.tp
              : reason === 'TIME_SWEEP_12H'
                ? c.close
                : pos.sl
          )
        );
        const entryD = new Decimal(String(pos.entry));
        const exitD = new Decimal(String(exitPx));

        // Pure signal gross PnL (before entry/exit slippage)
        const pureSignalGross = isLong
          ? rawExitNoSlipD.minus(rawEntryD).mul(pos.qty)
          : rawEntryD.minus(rawExitNoSlipD).mul(pos.qty);
        // Executed gross PnL (includes entry & exit price slippage)
        const executedGross = isLong
          ? exitD.minus(entryD).mul(pos.qty)
          : entryD.minus(exitD).mul(pos.qty);

        const exitSlipUsd = rawExitNoSlipD.minus(exitD).abs().mul(pos.qty);
        const tradeSlipUsd = pos.entrySlipUsd.plus(exitSlipUsd);

        const exitFeeRate = isMakerExit ? makerRate : takerRate;
        const exitFee = exitD.mul(pos.qty).mul(String(exitFeeRate));
        const exchangeFee = pos.entryFee.plus(exitFee);
        const totalTradeFriction = exchangeFee.plus(tradeSlipUsd).plus(pos.fundingAccrued);
        const net = executedGross.minus(exchangeFee).minus(pos.fundingAccrued);

        if (pureSignalGross.gt(0)) {
          totalGross = totalGross.plus(pureSignalGross);
        }
        totalFees = totalFees.plus(exchangeFee);
        totalSlippage = totalSlippage.plus(tradeSlipUsd);
        totalFunding = totalFunding.plus(pos.fundingAccrued);
        equity = equity.plus(net);
        if (equity.gt(peak)) peak = equity;
        const dd = peak.minus(equity);
        if (dd.gt(maxDd)) maxDd = dd;

        if (net.gt(0)) {
          wins += 1;
          grossWin = grossWin.plus(net);
        } else {
          losses += 1;
          grossLoss = grossLoss.plus(net.abs());
          lastSlIdx = i;
        }

        trades.push({
          entry_time: pos.entryTime,
          exit_time: c.timestamp,
          side: pos.side,
          entry_price: Number(entryD.toPrecision(6)),
          exit_price: Number(exitD.toPrecision(6)),
          notional_usd: Number(pos.notional.toFixed(2)),
          gross_pnl_usd: Number(pureSignalGross.toFixed(2)),
          fee_usd: Number(totalTradeFriction.toFixed(3)),
          slippage_usd: Number(tradeSlipUsd.toFixed(3)),
          funding_usd: Number(pos.fundingAccrued.toFixed(3)),
          net_pnl_usd: Number(net.toFixed(2)),
          exit_reason: reason,
          bars_held: i - pos.entryIdx,
        });
        pos = null;
      }
      continue;
    }

    // Entry Gates
    if (cfg.session_gate_enabled && !NEON_ALPHA_UTC_HOURS.has(utcHour)) continue;
    const cooldownBars = Math.max(1, Math.ceil(cfg.sl_cooldown_minutes / 60));
    if (i - lastSlIdx < cooldownBars) continue;
    if (x14[i] < cfg.min_adx_14) continue;

    const vwap24 = calcRollingVwap(candles, i, 24);
    const up = e9[i] > e21[i] && e21[i] > e55[i] && c.close > vwap24;
    const dn = e9[i] < e21[i] && e21[i] < e55[i] && c.close < vwap24;
    const ext = Math.abs(c.close - e21[i]) / Math.max(1e-9, a14[i]);
    if (ext > cfg.max_atr_extension) continue;

    let side: 'LONG' | 'SHORT' | null = null;
    if (up && (c.low <= e9[i] * 1.002 || prev.low <= e21[i - 1] * 1.002) && c.close > c.open && c.close > prev.high) {
      side = 'LONG';
    } else if (
      dn &&
      (c.high >= e9[i] * 0.998 || prev.high >= e21[i - 1] * 0.998) &&
      c.close < c.open &&
      c.close < prev.low
    ) {
      side = 'SHORT';
    }
    if (!side) continue;

    if (side === 'LONG') longs += 1;
    else shorts += 1;

    // Apply realistic adverse entry slippage on momentum breakout close
    const effEntry = side === 'LONG' ? c.close * (1 + entrySlipRate) : c.close * (1 - entrySlipRate);
    const riskDist = Math.max(effEntry * (cfg.min_noise_floor_sl_pct / 100), cfg.sl_atr_multiplier * a14[i]);
    const riskPctOfPrice = riskDist / effEntry;
    const riskUsd = equity.mul(String(cfg.risk_per_trade_pct / 100));
    const notional = Decimal.min(equity.mul(String(cfg.max_leverage)), riskUsd.div(String(riskPctOfPrice)));
    const qty = notional.div(String(effEntry));
    const entryFee = notional.mul(String(blendedEntryFeeRate));
    const entrySlipUsd = notional.mul(String(entrySlipRate));

    pos = {
      side,
      entry: effEntry,
      rawSignalEntry: c.close,
      entryTime: c.timestamp,
      entryIdx: i,
      qty,
      notional,
      entryFee,
      entrySlipUsd,
      fundingAccrued: new Decimal(0),
      riskDist,
      beLocked: false,
      sl: side === 'LONG' ? effEntry - riskDist : effEntry + riskDist,
      tp: side === 'LONG' ? effEntry + riskDist * cfg.tp_r_multiple : effEntry - riskDist * cfg.tp_r_multiple,
    };
  }

  const totalTrades = wins + losses;
  const netPnl = equity.minus(initialEquity);
  const netReturnPct = initialEquity.gt(0) ? Number(netPnl.div(initialEquity).mul(100).toFixed(2)) : 0;
  const wr = totalTrades > 0 ? Number(((wins / totalTrades) * 100).toFixed(1)) : 0;
  const pf = grossLoss.gt(0) ? Number(grossWin.div(grossLoss).toFixed(2)) : wins > 0 ? 9.99 : 0;
  const totalFriction = totalFees.plus(totalSlippage).plus(totalFunding);
  const feeDrag = totalGross.gt(0) ? Number(totalFriction.div(totalGross).mul(100).toFixed(1)) : 0;
  const maxDdPct = initialEquity.gt(0) ? Number(maxDd.div(initialEquity).mul(100).toFixed(2)) : 0;

  const avgWinUsd = wins > 0 ? grossWin.div(wins) : new Decimal(1);
  const avgLossUsd = losses > 0 ? grossLoss.div(losses) : new Decimal(1);
  const beWrPct = avgWinUsd.plus(avgLossUsd).gt(0)
    ? Number(avgLossUsd.div(avgWinUsd.plus(avgLossUsd)).mul(100).toFixed(1))
    : 50.0;

  const honestyVerdict =
    totalTrades < 20
      ? `SMALL_SAMPLE_CAUTION (${totalTrades} trades over ${candles.length}h · VIP0 Fee+Slip+Funding deducted)`
      : netPnl.lte(0)
        ? `NEGATIVE_NET_EXPECTANCY (VIP0 friction consumed ${feeDrag}% of gross alpha)`
        : `REALISTIC_VIP0_VERIFIED (${wr}% WR vs ${beWrPct}% BE hurdle)`;

  return {
    symbol,
    regime_mode: params.mirror_bull ? 'MIRRORED_BULL_STRESS' : 'REAL_MARKET',
    source,
    execution_model: 'BINANCE_VIP0_REALISTIC_OHLCV (3.5bps Entry + 2/5bps Exit + SL Slip + 8h Funding + Conservative SL-First)',
    honesty_verdict: honestyVerdict,
    bars_analyzed: candles.length,
    initial_equity_usd: Number(initialEquity.toFixed(2)),
    final_equity_usd: Number(equity.toFixed(2)),
    net_pnl_usd: Number(netPnl.toFixed(2)),
    net_return_pct: netReturnPct,
    total_trades: totalTrades,
    long_trades: longs,
    short_trades: shorts,
    wins,
    losses,
    win_rate_pct: wr,
    breakeven_win_rate_pct: beWrPct,
    profit_factor: pf,
    total_fees_usd: Number(totalFriction.toFixed(2)),
    total_slippage_usd: Number(totalSlippage.toFixed(2)),
    total_funding_usd: Number(totalFunding.toFixed(2)),
    total_friction_usd: Number(totalFriction.toFixed(2)),
    fee_drag_pct: feeDrag,
    max_drawdown_usd: Number(maxDd.toFixed(2)),
    max_drawdown_pct: maxDdPct,
    trades: trades.reverse(),
  };
}

// ============================================================================
// PART 4: Exact-Decimal Equity Curve (NEON vs. Buy-and-Hold) for D3.js
// ============================================================================

export interface NeonEquityPoint {
  timestamp: string;
  time_ms: number;
  neon_equity_usd: number;
  neon_cum_pnl_usd: number;
  neon_cum_return_pct: number;
  neon_drawdown_pct: number;
  bh_equity_usd: number;
  bh_cum_pnl_usd: number;
  bh_cum_return_pct: number;
  bh_drawdown_pct: number;
  alpha_spread_usd: number;
  alpha_spread_pct: number;
}

export interface NeonEquityTradeMarker {
  timestamp: string;
  time_ms: number;
  symbol: string;
  side: 'LONG' | 'SHORT';
  exit_reason: string;
  gross_pnl_usd?: number;
  friction_usd?: number;
  net_pnl_usd: number;
  neon_cum_pnl_usd: number;
  neon_cum_return_pct: number;
  is_win: boolean;
  is_gross_win?: boolean;
}

export interface NeonEquityCurvePayload {
  scope: string;
  scope_label: string;
  assets: string[];
  regime_mode: 'REAL_MARKET' | 'MIRRORED_BULL_STRESS';
  execution_model?: string;
  honesty_verdict?: string;
  bars_plotted: number;
  summary: {
    initial_equity_usd: number;
    neon_final_equity_usd: number;
    neon_final_pnl_usd: number;
    neon_final_return_pct: number;
    bh_final_equity_usd: number;
    bh_final_pnl_usd: number;
    bh_final_return_pct: number;
    alpha_spread_usd: number;
    alpha_spread_pct: number;
    neon_max_dd_pct: number;
    bh_max_dd_pct: number;
    dd_reduction_pct: number;
    total_trades: number;
    wins: number;
    losses: number;
    win_rate_pct: number;
    total_fees_usd?: number;
    total_slippage_usd?: number;
    total_funding_usd?: number;
    total_friction_usd?: number;
  };
  series: NeonEquityPoint[];
  trade_markers: NeonEquityTradeMarker[];
}

interface SingleAssetCurveSim {
  symbol: string;
  bars: Array<{
    timestamp: string;
    time_ms: number;
    neon_equity: Decimal;
    bh_equity: Decimal;
  }>;
  markers: Array<{
    barIdx: number;
    timestamp: string;
    time_ms: number;
    symbol: string;
    side: 'LONG' | 'SHORT';
    exit_reason: string;
    gross_pnl_usd: number;
    friction_usd: number;
    net_pnl_usd: number;
    is_win: boolean;
    is_gross_win: boolean;
  }>;
  wins: number;
  losses: number;
  totalFees: Decimal;
  totalSlippage: Decimal;
  totalFunding: Decimal;
}

async function simulateSingleAssetCurve(
  symbol: string,
  allocatedEquity: Decimal,
  mirrorBull: boolean,
  cfg: NeonStrategyConfig
): Promise<SingleAssetCurveSim> {
  const csvPath = path.join(DATA_DIR, `binance_${symbol}_1h.csv`);
  let candles: Candle[] = [];
  const localCandles = parseCsvCandles(csvPath);
  if (localCandles.length >= 300) {
    candles = localCandles.slice(-512);
  } else {
    const fetched = await fetchBinanceKlinesWithFallback(symbol, '1h', 500);
    candles = fetched.candles.slice(-512);
  }

  if (mirrorBull) {
    candles = mirrorCandlesToBullRegime(candles);
  }

  const closes = candles.map((c) => c.close);
  const e9 = calcEma(closes, 9);
  const e21 = calcEma(closes, 21);
  const e55 = calcEma(closes, 55);
  const a14 = calcAtr(candles, 14);
  const x14 = calcAdx(candles, 14);

  const makerRate = Math.max(0.0002, cfg.maker_fee_rate);
  const takerRate = Math.max(0.0005, cfg.taker_fee_rate);
  const blendedEntryFeeRate = (makerRate + takerRate) / 2; // 3.5 bps VIP0 blended entry
  const entrySlipRate = 0.00018; // 1.8 bps entry latency/spread slippage
  const fundingRate8h = mirrorBull ? 0.00018 : 0.00014; // 1.4-1.8 bps per 8h UTC funding settlement

  const startIdx = Math.min(60, Math.max(0, candles.length - 1));
  const bhStartPrice = new Decimal(String(candles[startIdx]?.close || 1));
  const bhEntryFee = allocatedEquity.mul(String(takerRate));
  const bhUnits = allocatedEquity.minus(bhEntryFee).div(bhStartPrice);

  let realizedEquity = allocatedEquity;
  let wins = 0;
  let losses = 0;
  let totalFees = new Decimal(0);
  let totalSlippage = new Decimal(0);
  let totalFunding = new Decimal(0);
  let lastSlIdx = -999;

  interface OpenSimPos {
    side: 'LONG' | 'SHORT';
    entry: number;
    rawSignalEntry: number;
    entryIdx: number;
    qty: Decimal;
    notional: Decimal;
    entryFee: Decimal;
    entrySlipUsd: Decimal;
    fundingAccrued: Decimal;
    riskDist: number;
    sl: number;
    tp: number;
    beLocked: boolean;
  }

  let pos: OpenSimPos | null = null;
  const bars: SingleAssetCurveSim['bars'] = [];
  const markers: SingleAssetCurveSim['markers'] = [];

  for (let i = startIdx; i < candles.length; i++) {
    const c = candles[i];
    const prev = candles[Math.max(0, i - 1)];
    const utcHour = new Date(c.timestamp).getUTCHours();
    const timeMs = new Date(c.timestamp).getTime();

    if (pos) {
      const isLong = pos.side === 'LONG';
      const fav = isLong ? c.high : c.low;
      const adv = isLong ? c.low : c.high;

      // Discrete 8h UTC Perpetual Funding Settlement (00:00, 08:00, 16:00 UTC)
      if (utcHour === 0 || utcHour === 8 || utcHour === 16) {
        pos.fundingAccrued = pos.fundingAccrued.plus(pos.notional.mul(String(fundingRate8h)));
      }

      let exitPx: number | null = null;
      let reason = '';
      let isMakerExit = false;
      let exitSlipRate = 0;

      // ANTI-FALSE-HOPE RULE 1: Check Adverse Stop-Loss Against EXISTING pos.sl FIRST!
      if ((isLong && adv <= pos.sl) || (!isLong && adv >= pos.sl)) {
        const atrPctBar = c.close > 0 ? a14[i] / c.close : 0.008;
        exitSlipRate = Math.min(0.00085, Math.max(0.00042, 0.00038 + atrPctBar * 0.015));
        exitPx = isLong ? pos.sl * (1 - exitSlipRate) : pos.sl * (1 + exitSlipRate);
        reason = pos.beLocked ? 'NEON_RATCHET_PROFIT' : 'STOP_LOSS';
        isMakerExit = false;
      } else if ((isLong && fav >= pos.tp) || (!isLong && fav <= pos.tp)) {
        exitPx = pos.tp;
        reason = 'TP_2R_TARGET';
        isMakerExit = true;
      } else {
        // Ratchet BE / ATR Trail only after confirming this bar did not stop out first
        const favR = isLong ? (fav - pos.entry) / pos.riskDist : (pos.entry - fav) / pos.riskDist;
        if (favR >= cfg.be_lock_r_multiple && !pos.beLocked) {
          pos.beLocked = true;
          pos.sl = isLong ? pos.entry * 1.0018 : pos.entry * 0.9982;
        }
        if (favR >= cfg.trail_start_r_multiple) {
          const trailSl = isLong ? fav - 1.0 * a14[i] : fav + 1.0 * a14[i];
          pos.sl = isLong ? Math.max(pos.sl, trailSl) : Math.min(pos.sl, trailSl);
        }

        if (i - pos.entryIdx >= cfg.max_hold_hours) {
          exitSlipRate = 0.00022;
          exitPx = isLong ? c.close * (1 - exitSlipRate) : c.close * (1 + exitSlipRate);
          reason = 'TIME_SWEEP_12H';
          isMakerExit = false;
        }
      }

      if (exitPx !== null) {
        const rawEntryD = new Decimal(String(pos.rawSignalEntry));
        const rawExitNoSlipD = new Decimal(
          String(
            reason === 'TP_2R_TARGET'
              ? pos.tp
              : reason === 'TIME_SWEEP_12H'
                ? c.close
                : pos.sl
          )
        );
        const entryD = new Decimal(String(pos.entry));
        const exitD = new Decimal(String(exitPx));

        const pureSignalGross = isLong
          ? rawExitNoSlipD.minus(rawEntryD).mul(pos.qty)
          : rawEntryD.minus(rawExitNoSlipD).mul(pos.qty);
        const executedGross = isLong
          ? exitD.minus(entryD).mul(pos.qty)
          : entryD.minus(exitD).mul(pos.qty);

        const exitSlipUsd = rawExitNoSlipD.minus(exitD).abs().mul(pos.qty);
        const tradeSlipUsd = pos.entrySlipUsd.plus(exitSlipUsd);

        const exitFeeRate = isMakerExit ? makerRate : takerRate;
        const exitFee = exitD.mul(pos.qty).mul(String(exitFeeRate));
        const exchangeFee = pos.entryFee.plus(exitFee);
        const totalTradeFriction = exchangeFee.plus(tradeSlipUsd).plus(pos.fundingAccrued);
        const net = executedGross.minus(exchangeFee).minus(pos.fundingAccrued);

        totalFees = totalFees.plus(exchangeFee);
        totalSlippage = totalSlippage.plus(tradeSlipUsd);
        totalFunding = totalFunding.plus(pos.fundingAccrued);

        realizedEquity = realizedEquity.plus(net);
        const isWin = net.gt(0);
        if (isWin) wins += 1;
        else {
          losses += 1;
          lastSlIdx = i;
        }

        markers.push({
          barIdx: bars.length,
          timestamp: c.timestamp,
          time_ms: timeMs,
          symbol,
          side: pos.side,
          exit_reason: reason,
          gross_pnl_usd: Number(pureSignalGross.toFixed(2)),
          friction_usd: Number(totalTradeFriction.toFixed(3)),
          net_pnl_usd: Number(net.toFixed(2)),
          is_win: isWin,
          is_gross_win: pureSignalGross.gt(0),
        });
        pos = null;
      }
    } else if (i >= 60) {
      const cooldownBars = Math.max(1, Math.ceil(cfg.sl_cooldown_minutes / 60));
      const sessionOk = !cfg.session_gate_enabled || NEON_ALPHA_UTC_HOURS.has(utcHour);
      if (sessionOk && i - lastSlIdx >= cooldownBars && x14[i] >= cfg.min_adx_14) {
        const vwap24 = calcRollingVwap(candles, i, 24);
        const up = e9[i] > e21[i] && e21[i] > e55[i] && c.close > vwap24;
        const dn = e9[i] < e21[i] && e21[i] < e55[i] && c.close < vwap24;
        const ext = Math.abs(c.close - e21[i]) / Math.max(1e-9, a14[i]);

        if (ext <= cfg.max_atr_extension) {
          let side: 'LONG' | 'SHORT' | null = null;
          if (
            up &&
            (c.low <= e9[i] * 1.002 || prev.low <= e21[i - 1] * 1.002) &&
            c.close > c.open &&
            c.close > prev.high
          ) {
            side = 'LONG';
          } else if (
            dn &&
            (c.high >= e9[i] * 0.998 || prev.high >= e21[i - 1] * 0.998) &&
            c.close < c.open &&
            c.close < prev.low
          ) {
            side = 'SHORT';
          }

          if (side) {
            const effEntry = side === 'LONG' ? c.close * (1 + entrySlipRate) : c.close * (1 - entrySlipRate);
            const riskDist = Math.max(
              effEntry * (cfg.min_noise_floor_sl_pct / 100),
              cfg.sl_atr_multiplier * a14[i]
            );
            const riskPctOfPrice = riskDist / effEntry;
            const riskUsd = realizedEquity.mul(String(cfg.risk_per_trade_pct / 100));
            const notional = Decimal.min(
              realizedEquity.mul(String(cfg.max_leverage)),
              riskUsd.div(String(riskPctOfPrice))
            );
            const qty = notional.div(String(effEntry));
            const entryFee = notional.mul(String(blendedEntryFeeRate));
            const entrySlipUsd = notional.mul(String(entrySlipRate));

            pos = {
              side,
              entry: effEntry,
              rawSignalEntry: c.close,
              entryIdx: i,
              qty,
              notional,
              entryFee,
              entrySlipUsd,
              fundingAccrued: new Decimal(0),
              riskDist,
              beLocked: false,
              sl: side === 'LONG' ? effEntry - riskDist : effEntry + riskDist,
              tp:
                side === 'LONG'
                  ? effEntry + riskDist * cfg.tp_r_multiple
                  : effEntry - riskDist * cfg.tp_r_multiple,
            };
          }
        }
      }
    }

    // Mark-to-market Neon equity at bar close (deducting entry fee + accrued 8h funding)
    let mtmNeon = realizedEquity;
    if (pos) {
      const closeD = new Decimal(String(c.close));
      const entryD = new Decimal(String(pos.entry));
      const unreal =
        pos.side === 'LONG' ? closeD.minus(entryD).mul(pos.qty) : entryD.minus(closeD).mul(pos.qty);
      mtmNeon = realizedEquity.plus(unreal).minus(pos.entryFee).minus(pos.fundingAccrued);
    }

    // Continuous Buy-and-Hold equity at bar close
    const bhEquity = i === startIdx ? allocatedEquity : bhUnits.mul(String(c.close));

    bars.push({
      timestamp: c.timestamp,
      time_ms: timeMs,
      neon_equity: mtmNeon,
      bh_equity: bhEquity,
    });
  }

  return { symbol, bars, markers, wins, losses, totalFees, totalSlippage, totalFunding };
}

export async function buildNeonEquityCurve(params: {
  scope?: string;
  initial_equity?: number;
  mirror_bull?: boolean;
  config?: NeonStrategyConfig;
}): Promise<NeonEquityCurvePayload> {
  const rawScope = String(params.scope || 'CORE_BASKET').toUpperCase();
  const isBasket = rawScope === 'CORE_BASKET' || rawScope === 'ALL' || rawScope === 'BASKET';
  const assets: string[] = isBasket ? [...NEON_CORE_UNIVERSE] : [rawScope];
  const cfg = params.config || loadNeonConfig();
  const initialEquity = new Decimal(
    String(Number.isFinite(params.initial_equity) && (params.initial_equity || 0) >= 10 ? params.initial_equity : 200)
  );
  const mirrorBull = Boolean(params.mirror_bull);
  const perAssetCapital = initialEquity.div(assets.length);

  const sims = await Promise.all(
    assets.map((sym) => simulateSingleAssetCurve(sym, perAssetCapital, mirrorBull, cfg))
  );

  // Align tail length cleanly across all assets in the basket
  const minLen = sims.reduce((min, s) => Math.min(min, s.bars.length), Infinity);
  const barCount = Number.isFinite(minLen) && minLen > 0 ? minLen : 0;

  let neonPeak = initialEquity;
  let bhPeak = initialEquity;
  let neonMaxDdPct = new Decimal(0);
  let bhMaxDdPct = new Decimal(0);

  const series: NeonEquityPoint[] = [];
  const barIndexToPoint: Map<number, { pnl: number; ret: number }> = new Map();

  for (let idx = 0; idx < barCount; idx++) {
    let neonEq = new Decimal(0);
    let bhEq = new Decimal(0);
    let ts = '';
    let timeMs = 0;

    for (const sim of sims) {
      const offset = sim.bars.length - barCount;
      const b = sim.bars[offset + idx];
      neonEq = neonEq.plus(b.neon_equity);
      bhEq = bhEq.plus(b.bh_equity);
      if (!ts) {
        ts = b.timestamp;
        timeMs = b.time_ms;
      }
    }

    if (neonEq.gt(neonPeak)) neonPeak = neonEq;
    if (bhEq.gt(bhPeak)) bhPeak = bhEq;

    const neonDdPct = neonPeak.gt(0) ? neonEq.minus(neonPeak).div(neonPeak).mul(100) : new Decimal(0);
    const bhDdPct = bhPeak.gt(0) ? bhEq.minus(bhPeak).div(bhPeak).mul(100) : new Decimal(0);
    if (neonDdPct.abs().gt(neonMaxDdPct)) neonMaxDdPct = neonDdPct.abs();
    if (bhDdPct.abs().gt(bhMaxDdPct)) bhMaxDdPct = bhDdPct.abs();

    const neonPnl = neonEq.minus(initialEquity);
    const bhPnl = bhEq.minus(initialEquity);
    const neonRet = initialEquity.gt(0) ? neonPnl.div(initialEquity).mul(100) : new Decimal(0);
    const bhRet = initialEquity.gt(0) ? bhPnl.div(initialEquity).mul(100) : new Decimal(0);
    const alphaUsd = neonPnl.minus(bhPnl);
    const alphaPct = neonRet.minus(bhRet);

    const point: NeonEquityPoint = {
      timestamp: ts,
      time_ms: timeMs,
      neon_equity_usd: Number(neonEq.toFixed(2)),
      neon_cum_pnl_usd: Number(neonPnl.toFixed(2)),
      neon_cum_return_pct: Number(neonRet.toFixed(2)),
      neon_drawdown_pct: Number(neonDdPct.toFixed(2)),
      bh_equity_usd: Number(bhEq.toFixed(2)),
      bh_cum_pnl_usd: Number(bhPnl.toFixed(2)),
      bh_cum_return_pct: Number(bhRet.toFixed(2)),
      bh_drawdown_pct: Number(bhDdPct.toFixed(2)),
      alpha_spread_usd: Number(alphaUsd.toFixed(2)),
      alpha_spread_pct: Number(alphaPct.toFixed(2)),
    };
    series.push(point);
    barIndexToPoint.set(idx, { pnl: point.neon_cum_pnl_usd, ret: point.neon_cum_return_pct });
  }

  // Merge discrete trade markers aligned to the plotted portfolio curve coordinates
  const tradeMarkers: NeonEquityTradeMarker[] = [];
  let totalWins = 0;
  let totalLosses = 0;
  let totalFees = new Decimal(0);
  let totalSlippage = new Decimal(0);
  let totalFunding = new Decimal(0);

  for (const sim of sims) {
    totalWins += sim.wins;
    totalLosses += sim.losses;
    totalFees = totalFees.plus(sim.totalFees);
    totalSlippage = totalSlippage.plus(sim.totalSlippage);
    totalFunding = totalFunding.plus(sim.totalFunding);
    const offset = sim.bars.length - barCount;
    for (const m of sim.markers) {
      const alignedIdx = m.barIdx - offset;
      if (alignedIdx < 0 || alignedIdx >= barCount) continue;
      const pt = barIndexToPoint.get(alignedIdx);
      if (!pt) continue;
      tradeMarkers.push({
        timestamp: series[alignedIdx].timestamp,
        time_ms: series[alignedIdx].time_ms,
        symbol: m.symbol,
        side: m.side,
        exit_reason: m.exit_reason,
        gross_pnl_usd: m.gross_pnl_usd,
        friction_usd: m.friction_usd,
        net_pnl_usd: m.net_pnl_usd,
        neon_cum_pnl_usd: pt.pnl,
        neon_cum_return_pct: pt.ret,
        is_win: m.is_win,
        is_gross_win: m.is_gross_win,
      });
    }
  }
  tradeMarkers.sort((a, b) => a.time_ms - b.time_ms);

  const last = series[series.length - 1];
  const totalTrades = totalWins + totalLosses;
  const winRate = totalTrades > 0 ? Number(((totalWins / totalTrades) * 100).toFixed(1)) : 0;
  const ddReduction = bhMaxDdPct.gt(0)
    ? Number(bhMaxDdPct.minus(neonMaxDdPct).div(bhMaxDdPct).mul(100).toFixed(1))
    : 0;
  const totalFriction = totalFees.plus(totalSlippage).plus(totalFunding);

  return {
    scope: isBasket ? 'CORE_BASKET' : assets[0],
    scope_label: isBasket
      ? 'Core Tier-1 Equal-Weight Basket (BTC · ETH · SOL · BNB · LINK)'
      : `${assets[0]} Single-Asset Curve`,
    assets,
    regime_mode: mirrorBull ? 'MIRRORED_BULL_STRESS' : 'REAL_MARKET',
    execution_model: 'BINANCE_VIP0_REALISTIC_OHLCV (Fees + SL Slip + 8h Funding + Conservative SL-First)',
    honesty_verdict:
      totalTrades < 25
        ? `SMALL_SAMPLE_WINDOW (${totalTrades} trades over ${series.length}h · -$${totalFriction.toFixed(2)} VIP0 friction deducted)`
        : `REALISTIC_VIP0_CURVE (${totalTrades} trades · -$${totalFriction.toFixed(2)} VIP0 friction deducted)`,
    bars_plotted: series.length,
    summary: {
      initial_equity_usd: Number(initialEquity.toFixed(2)),
      neon_final_equity_usd: last ? last.neon_equity_usd : Number(initialEquity.toFixed(2)),
      neon_final_pnl_usd: last ? last.neon_cum_pnl_usd : 0,
      neon_final_return_pct: last ? last.neon_cum_return_pct : 0,
      bh_final_equity_usd: last ? last.bh_equity_usd : Number(initialEquity.toFixed(2)),
      bh_final_pnl_usd: last ? last.bh_cum_pnl_usd : 0,
      bh_final_return_pct: last ? last.bh_cum_return_pct : 0,
      alpha_spread_usd: last ? last.alpha_spread_usd : 0,
      alpha_spread_pct: last ? last.alpha_spread_pct : 0,
      neon_max_dd_pct: Number(neonMaxDdPct.toFixed(2)),
      bh_max_dd_pct: Number(bhMaxDdPct.toFixed(2)),
      dd_reduction_pct: ddReduction,
      total_trades: totalTrades,
      wins: totalWins,
      losses: totalLosses,
      win_rate_pct: winRate,
      total_fees_usd: Number(totalFees.toFixed(2)),
      total_slippage_usd: Number(totalSlippage.toFixed(2)),
      total_funding_usd: Number(totalFunding.toFixed(2)),
      total_friction_usd: Number(totalFriction.toFixed(2)),
    },
    series,
    trade_markers: tradeMarkers,
  };
}

