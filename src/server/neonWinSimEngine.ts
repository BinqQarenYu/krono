import fs from 'fs';
import Decimal from 'decimal.js';
import { LIVE_AUDIT_PATH, readLiveAuditSummaryCached } from './dataStore.js';
import type { CandlestickDecisionMode } from './neonCandlestickEngine.js';
import type {
  BotSimTracker,
  CandlestickModeModifiers,
  EmpiricalRPools,
  MarkovProfile,
  NeonSimBotSummary,
  NeonWinScenarioId,
  RegimeModifiers,
  SimMarketRegime,
  SingleTradeSimInput,
  SingleTradeSimOutput,
} from './neonWinSimTypes.js';

export const REGIME_LIST: SimMarketRegime[] = [
  'TREND_EXPANSION',
  'BALANCED_ROTATION',
  'CHOP_WHIPSAW',
  'VOL_LIQUIDATION_SHOCK',
];

interface RawLiveAuditTrade {
  symbol?: string;
  notional?: number | string;
  gross_pnl?: number | string;
  net_pnl?: number | string;
  fee?: number | string;
  duration_seconds?: number;
}

interface CachedLiveLedgerPool {
  checkedAt: number;
  mtimeMs: number;
  tradesCount: number;
  rawWinRate: number;
  winRs: number[];
  lossRs: number[];
}

let cachedLiveLedgerPool: CachedLiveLedgerPool | null = null;

/**
 * Extracts normalized R-multiples from the real historical Binance Futures ledger
 * (data/live_audit_summary.json) using exact Decimal math, cached by file mtime.
 */
export function loadLiveLedgerRPool(): CachedLiveLedgerPool {
  const now = Date.now();
  if (cachedLiveLedgerPool && now - cachedLiveLedgerPool.checkedAt < 10_000) {
    return cachedLiveLedgerPool;
  }

  let mtimeMs = 0;
  try {
    mtimeMs = fs.statSync(LIVE_AUDIT_PATH).mtimeMs;
    if (cachedLiveLedgerPool && cachedLiveLedgerPool.mtimeMs === mtimeMs) {
      cachedLiveLedgerPool.checkedAt = now;
      return cachedLiveLedgerPool;
    }
  } catch {
    return (
      cachedLiveLedgerPool || {
        checkedAt: now,
        mtimeMs: 0,
        tradesCount: 0,
        rawWinRate: 0.505,
        winRs: [],
        lossRs: [],
      }
    );
  }

  const audit = readLiveAuditSummaryCached() as {
    macro_trades?: RawLiveAuditTrade[];
    scalp_trades?: RawLiveAuditTrade[];
  };

  const allTrades = [...(audit.macro_trades || []), ...(audit.scalp_trades || [])];
  const winRs: number[] = [];
  const lossRs: number[] = [];
  let grossWins = 0;
  let validCount = 0;
  const riskUnitFracD = new Decimal('0.012'); // 1.20% stop distance risk unit

  for (const t of allTrades) {
    const notD = new Decimal(String(t.notional ?? 0)).abs();
    const gpD = new Decimal(String(t.gross_pnl ?? t.net_pnl ?? 0));
    if (notD.lte(0)) continue;
    validCount += 1;
    // Gross return in R-units (before fees, since simulator applies explicit VIP0 fees + slip)
    const rD = gpD.div(notD).div(riskUnitFracD);
    if (gpD.gt(0)) {
      grossWins += 1;
      const clamped = Number(Decimal.min('2.85', Decimal.max('0.10', rD)).toFixed(2));
      winRs.push(clamped);
    } else if (gpD.lt(0)) {
      const clamped = Number(Decimal.min('1.65', Decimal.max('0.20', rD.abs())).toFixed(2));
      lossRs.push(clamped);
    }
  }

  const pool: CachedLiveLedgerPool = {
    checkedAt: now,
    mtimeMs,
    tradesCount: validCount,
    rawWinRate: validCount >= 10 ? grossWins / validCount : 0.51,
    winRs,
    lossRs,
  };
  cachedLiveLedgerPool = pool;
  return pool;
}

export function normalizeScenarioId(raw?: string): NeonWinScenarioId {
  const s = String(raw || 'REALISTIC_LIVE_FRICTION').toUpperCase();
  if (s === 'FAVORABLE_TREND_REALISTIC' || s === 'BULL_TREND_WIN') {
    return 'FAVORABLE_TREND_REALISTIC';
  }
  if (s === 'CHOP_STRESS_REALISTIC' || s === 'CONSERVATIVE_GUARD') {
    return 'CHOP_STRESS_REALISTIC';
  }
  if (s === 'IDEAL_ZERO_FRICTION') {
    return 'IDEAL_ZERO_FRICTION';
  }
  return 'REALISTIC_LIVE_FRICTION';
}

export function getMarkovProfile(scenario: NeonWinScenarioId): MarkovProfile {
  switch (scenario) {
    case 'FAVORABLE_TREND_REALISTIC':
      return {
        label: 'Favorable Trend Regime (Live-Calibrated Friction)',
        description:
          'Bullish trend regime with full VIP0 2/5 bps fees, live-ledger R-shrinkage, 25% OOS decay, toxic maker fills, chase-taker fallback, fat-tail SL slippage, and crowded 8h funding.',
        zeroFriction: false,
        initialRegime: 'TREND_EXPANSION',
        transitions: {
          TREND_EXPANSION: [0.64, 0.20, 0.10, 0.06],
          BALANCED_ROTATION: [0.34, 0.40, 0.18, 0.08],
          CHOP_WHIPSAW: [0.22, 0.28, 0.40, 0.10],
          VOL_LIQUIDATION_SHOCK: [0.20, 0.34, 0.28, 0.18],
        },
        neon5WinOffset: 0.025,
        neon6WinOffset: 0.02,
        neon5TradesPerDay: 0.58,
        neon6TradesPerDay: 0.72,
        neon5MakerEntryProb: 0.36,
        neon6MakerEntryProb: 0.58,
        missedWinLimitProb5: 0.22,
        missedWinLimitProb6: 0.16,
        oosAlphaDecayFrac: 0.25,
        liveLedgerBlendWeight: 0.60,
        epistemicSigma: 0.022,
      };

    case 'CHOP_STRESS_REALISTIC':
      return {
        label: 'Chop & Vol-Shock Stress (Adverse Regime)',
        description:
          'Hostile range-whipsaw, stop-hunt sweeps, and persistent liquidation shock clusters. Tests capital survival when edge turns negative after all-in Binance friction.',
        zeroFriction: false,
        initialRegime: 'CHOP_WHIPSAW',
        transitions: {
          TREND_EXPANSION: [0.38, 0.24, 0.26, 0.12],
          BALANCED_ROTATION: [0.12, 0.34, 0.38, 0.16],
          CHOP_WHIPSAW: [0.09, 0.21, 0.54, 0.16],
          VOL_LIQUIDATION_SHOCK: [0.08, 0.18, 0.44, 0.30],
        },
        neon5WinOffset: -0.022,
        neon6WinOffset: -0.014,
        neon5TradesPerDay: 0.50,
        neon6TradesPerDay: 0.64,
        neon5MakerEntryProb: 0.34,
        neon6MakerEntryProb: 0.54,
        missedWinLimitProb5: 0.20,
        missedWinLimitProb6: 0.16,
        oosAlphaDecayFrac: 0.25,
        liveLedgerBlendWeight: 0.65,
        epistemicSigma: 0.025,
      };

    case 'IDEAL_ZERO_FRICTION':
      return {
        label: 'Ideal Backtest Illusion (Zero Friction A/B)',
        description:
          'Naive backtest upper bound: 0 slippage, 0 funding, 0 OOS decay, 0 toxic fills, and 100% 2 bps maker fills. Use ONLY to expose how much false hope naive backtests create.',
        zeroFriction: true,
        initialRegime: 'BALANCED_ROTATION',
        transitions: {
          TREND_EXPANSION: [0.58, 0.24, 0.12, 0.06],
          BALANCED_ROTATION: [0.24, 0.44, 0.24, 0.08],
          CHOP_WHIPSAW: [0.16, 0.26, 0.48, 0.10],
          VOL_LIQUIDATION_SHOCK: [0.15, 0.32, 0.35, 0.18],
        },
        neon5WinOffset: 0.0,
        neon6WinOffset: 0.015,
        neon5TradesPerDay: 0.56,
        neon6TradesPerDay: 0.72,
        neon5MakerEntryProb: 1.0,
        neon6MakerEntryProb: 1.0,
        missedWinLimitProb5: 0.0,
        missedWinLimitProb6: 0.0,
        oosAlphaDecayFrac: 0.0,
        liveLedgerBlendWeight: 0.0,
        epistemicSigma: 0.0,
      };

    case 'REALISTIC_LIVE_FRICTION':
    default:
      return {
        label: 'Live-Calibrated Binance VIP0 (Anti-False-Hope)',
        description:
          '60/40 Live-Ledger + OHLCV bootstrap, 25% OOS alpha decay, VIP0 2/5 bps fees, toxic maker fills, chase-taker slippage, stop-hunt wicks, fat-tail SL jumps, and 8h funding.',
        zeroFriction: false,
        initialRegime: 'BALANCED_ROTATION',
        transitions: {
          TREND_EXPANSION: [0.56, 0.25, 0.13, 0.06],
          BALANCED_ROTATION: [0.24, 0.43, 0.25, 0.08],
          CHOP_WHIPSAW: [0.16, 0.26, 0.48, 0.10],
          VOL_LIQUIDATION_SHOCK: [0.15, 0.32, 0.35, 0.18],
        },
        neon5WinOffset: 0.0,
        neon6WinOffset: 0.01,
        neon5TradesPerDay: 0.54,
        neon6TradesPerDay: 0.68,
        neon5MakerEntryProb: 0.36,
        neon6MakerEntryProb: 0.58,
        missedWinLimitProb5: 0.22,
        missedWinLimitProb6: 0.16,
        oosAlphaDecayFrac: 0.25,
        liveLedgerBlendWeight: 0.60,
        epistemicSigma: 0.022,
      };
  }
}

export function createRng(seed: number): () => number {
  let a = seed >>> 0;
  return function () {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

export function sampleStandardNormal(rng: () => number): number {
  const u1 = Math.max(1e-9, rng());
  const u2 = rng();
  return Math.sqrt(-2.0 * Math.log(u1)) * Math.cos(2.0 * Math.PI * u2);
}

// Abramowitz & Stegun normal CDF approximation for exact one-sided p-value & Deflated Sharpe
export function normalCdf(z: number): number {
  const sign = z < 0 ? -1 : 1;
  const x = Math.abs(z) / Math.SQRT2;
  const t = 1 / (1 + 0.3275911 * x);
  const a1 = 0.254829592;
  const a2 = -0.284496736;
  const a3 = 1.421413741;
  const a4 = -1.453152027;
  const a5 = 1.061405429;
  const erf = 1 - (((((a5 * t + a4) * t + a3) * t + a2) * t + a1) * t) * Math.exp(-x * x);
  return 0.5 * (1 + sign * erf);
}

export function nextMarkovRegime(
  current: SimMarketRegime,
  transitions: Record<SimMarketRegime, [number, number, number, number]>,
  rng: () => number
): SimMarketRegime {
  const probs = transitions[current];
  const u = rng();
  let cum = 0;
  for (let i = 0; i < REGIME_LIST.length; i++) {
    cum += probs[i];
    if (u <= cum) return REGIME_LIST[i];
  }
  return 'BALANCED_ROTATION';
}

export function percentileSorted(sortedVals: number[], p: number): number {
  if (sortedVals.length === 0) return 0;
  const idx = Math.min(
    sortedVals.length - 1,
    Math.max(0, Math.floor((p / 100) * (sortedVals.length - 1)))
  );
  return sortedVals[idx];
}

export function getRegimeModifiers(regime: SimMarketRegime, dynamicAdapt: boolean): RegimeModifiers {
  switch (regime) {
    case 'TREND_EXPANSION':
      return {
        winDelta: 0.042,
        winRScale: 1.12,
        freqScale: 1.12,
        slSlippageBps: 4.0,
        fatTailJumpBps: 14.0,
        fatTailProb: 0.035,
        stopHuntProb: 0.018,
        entrySpreadBps: 2.0,
        fundingPer8hBps: 2.6, // Crowded trend funding (~0.026% per 8h on Binance)
        dynamicRiskMult: dynamicAdapt ? 1.08 : 1.0,
      };
    case 'CHOP_WHIPSAW':
      return {
        winDelta: -0.042,
        winRScale: 0.86,
        freqScale: dynamicAdapt ? 0.68 : 0.96,
        slSlippageBps: 5.8,
        fatTailJumpBps: 18.0,
        fatTailProb: 0.05,
        stopHuntProb: 0.04,
        entrySpreadBps: 2.4,
        fundingPer8hBps: 1.0,
        dynamicRiskMult: dynamicAdapt ? 0.68 : 1.0,
      };
    case 'VOL_LIQUIDATION_SHOCK':
      return {
        winDelta: -0.072,
        winRScale: 1.02,
        freqScale: dynamicAdapt ? 0.56 : 0.92,
        slSlippageBps: 11.5,
        fatTailJumpBps: 30.0,
        fatTailProb: 0.11,
        stopHuntProb: 0.06,
        entrySpreadBps: 4.2,
        fundingPer8hBps: 1.8,
        dynamicRiskMult: dynamicAdapt ? 0.58 : 1.0,
      };
    case 'BALANCED_ROTATION':
    default:
      return {
        winDelta: 0.0,
        winRScale: 1.0,
        freqScale: 1.0,
        slSlippageBps: 3.6,
        fatTailJumpBps: 12.0,
        fatTailProb: 0.03,
        stopHuntProb: 0.02,
        entrySpreadBps: 1.8,
        fundingPer8hBps: 1.1, // Binance 0.01% baseline + slight positive skew
        dynamicRiskMult: 1.0,
      };
  }
}

export function getCandlestickModeModifiers(mode: CandlestickDecisionMode): CandlestickModeModifiers {
  switch (mode) {
    case 'VETO_CONFIRM':
      return {
        label: 'Candlestick Veto & Maker Gate',
        roleSummary:
          'Blocks opposing reversal knives, routes Pin-Bar / Inside-Bar to Maker limit, ratchets SL on exhaustion stars.',
        freqMult: 0.85,
        winDelta: 0.024, // Conservative OOS-haircutted confluence lift (+2.4 pp)
        makerEntryBoost: 0.08,
        slSlipScale: 0.86,
        lossRScale: 0.95,
      };
    case 'DIRECT_TRIGGER':
      return {
        label: 'Raw Top-25 Direct Trigger',
        roleSummary:
          'Fires standalone entries on all 25 patterns — increases trade count, taker market fills, and stop-hunt drag.',
        freqMult: 1.62,
        winDelta: -0.055,
        makerEntryBoost: -0.16,
        slSlipScale: 1.24,
        lossRScale: 1.06,
      };
    case 'OFF':
    default:
      return {
        label: 'Candlesticks Off (Pure Kronos 6-Gate)',
        roleSummary: 'Baseline NEON v2.0 execution using Kronos K-line context and 6 institutional gates only.',
        freqMult: 1.0,
        winDelta: 0.0,
        makerEntryBoost: 0.0,
        slSlipScale: 1.0,
        lossRScale: 1.0,
      };
  }
}

export function extractEmpiricalRPools(
  markers: Array<{
    net_pnl_usd: number;
    gross_pnl_usd?: number;
    is_win: boolean;
    is_gross_win?: boolean;
  }>,
  riskPerAssetTradeUsd: number,
  fallbackTpR: number,
  profile: MarkovProfile
): EmpiricalRPools {
  const ohlcvWinRs: number[] = [];
  const ohlcvLossRs: number[] = [];
  const riskFloor = Math.max(0.15, riskPerAssetTradeUsd);

  for (const m of markers) {
    // Use pre-friction gross_pnl_usd so the Monte Carlo / Hero engine applies VIP0 friction exactly once
    const rawPnl = typeof m.gross_pnl_usd === 'number' ? m.gross_pnl_usd : m.net_pnl_usd;
    const isGrossWin = typeof m.is_gross_win === 'boolean' ? m.is_gross_win : m.is_win;
    const r = rawPnl / riskFloor;
    if (isGrossWin && r > 0.03) {
      ohlcvWinRs.push(Math.min(2.85, Math.max(0.12, Number(r.toFixed(2)))));
    } else if (!isGrossWin) {
      ohlcvLossRs.push(Math.min(1.55, Math.max(0.25, Number(Math.abs(r).toFixed(2)))));
    }
  }

  if (ohlcvWinRs.length < 6) {
    ohlcvWinRs.push(0.22, 0.72, 1.15, 1.45, 1.75, Math.min(2.2, fallbackTpR));
  }
  if (ohlcvLossRs.length < 6) {
    ohlcvLossRs.push(0.48, 0.85, 0.96, 1.02, 1.08, 1.2);
  }

  const livePool = loadLiveLedgerRPool();
  const rawOhlcvWr =
    markers.length >= 10
      ? markers.filter((m) => (typeof m.is_gross_win === 'boolean' ? m.is_gross_win : m.is_win)).length /
        markers.length
      : 0.535;
  const boundedOhlcvWr = Math.min(0.585, Math.max(0.46, rawOhlcvWr));

  // Apply 25% OOS alpha decay ONLY to the in-sample OHLCV component (live trades are already out-of-sample!)
  const oosDecayedOhlcvWr = 0.50 + (boundedOhlcvWr - 0.50) * (1 - profile.oosAlphaDecayFrac);

  // Bayesian blend: 60% real observed Binance gross WR (54.6%) + 40% OOS-decayed OHLCV replay
  const wLive = livePool.tradesCount >= 20 ? profile.liveLedgerBlendWeight : 0;
  const blendedWr = wLive * livePool.rawWinRate + (1 - wLive) * oosDecayedOhlcvWr;
  const baseWinProb = Math.min(0.58, Math.max(0.46, blendedWr));

  return {
    baseWinProb,
    ohlcvWinRs,
    ohlcvLossRs,
    liveWinRs: livePool.winRs.length >= 10 ? livePool.winRs : ohlcvWinRs,
    liveLossRs: livePool.lossRs.length >= 10 ? livePool.lossRs : ohlcvLossRs,
    liveTradesCount: livePool.tradesCount,
    liveRawWinRatePct: Number((livePool.rawWinRate * 100).toFixed(1)),
  };
}

export function createBotTracker(
  botId: 'BOT-05' | 'BOT-06',
  botName: 'NEON-5' | 'NEON-6',
  role: string,
  allocatedEquity: Decimal
): BotSimTracker {
  return {
    botId,
    botName,
    role,
    initialEquity: allocatedEquity,
    equity: allocatedEquity,
    peakEquity: allocatedEquity,
    maxDdPct: new Decimal(0),
    grossProfit: new Decimal(0),
    grossLoss: new Decimal(0),
    grossBeforeFriction: new Decimal(0),
    feesPaid: new Decimal(0),
    slippagePaid: new Decimal(0),
    fundingPaid: new Decimal(0),
    adverseSelectionDrag: new Decimal(0),
    takerFeesAlt: new Decimal(0),
    totalNotional: new Decimal(0),
    trades: 0,
    wins: 0,
    losses: 0,
    makerLegs: 0,
    totalLegs: 0,
    missedLimitFills: 0,
    chaseTakerConversions: 0,
    stopHuntWickouts: 0,
    fatTailSlEvents: 0,
    apiGlitchEvents: 0,
    throttledTrades: 0,
    slFillsCount: 0,
    sumR: new Decimal(0),
    bestTrade: new Decimal(0),
    worstTrade: new Decimal(0),
    currentWinStreak: 0,
    longestWinStreak: 0,
    consecutiveLosses: 0,
    longestLossStreak: 0,
  };
}

export function finalizeBotSummary(tr: BotSimTracker): NeonSimBotSummary {
  const netPnlD = tr.equity.minus(tr.initialEquity);
  const retPctD = tr.initialEquity.gt(0)
    ? netPnlD.div(tr.initialEquity).mul(100)
    : new Decimal(0);
  const wrD = tr.trades > 0 ? new Decimal(tr.wins).div(tr.trades).mul(100) : new Decimal(0);
  const pfD = tr.grossLoss.gt(0)
    ? tr.grossProfit.div(tr.grossLoss)
    : tr.grossProfit.gt(0)
    ? new Decimal(9.99)
    : new Decimal(0);
  const avgRD = tr.trades > 0 ? tr.sumR.div(tr.trades) : new Decimal(0);
  const feeSavingsD = Decimal.max(0, tr.takerFeesAlt.minus(tr.feesPaid));
  const makerRatio =
    tr.totalLegs > 0 ? Number(new Decimal(tr.makerLegs).div(tr.totalLegs).mul(100).toFixed(1)) : 0;

  return {
    bot_id: tr.botId,
    bot_name: tr.botName,
    role: tr.role,
    allocated_equity_usd: Number(tr.initialEquity.toFixed(2)),
    final_equity_usd: Number(tr.equity.toFixed(2)),
    net_pnl_usd: Number(netPnlD.toFixed(2)),
    return_pct: Number(retPctD.toFixed(2)),
    trades: tr.trades,
    wins: tr.wins,
    losses: tr.losses,
    win_rate_pct: Number(wrD.toFixed(1)),
    profit_factor: Number(Decimal.min(9.99, pfD).toFixed(2)),
    avg_r_multiple: Number(avgRD.toFixed(2)),
    max_drawdown_pct: Number(tr.maxDdPct.toFixed(2)),
    best_trade_usd: Number(tr.bestTrade.toFixed(2)),
    worst_trade_usd: Number(tr.worstTrade.toFixed(2)),
    fees_paid_usd: Number(tr.feesPaid.toFixed(2)),
    slippage_paid_usd: Number(tr.slippagePaid.toFixed(2)),
    funding_paid_usd: Number(tr.fundingPaid.toFixed(2)),
    missed_limit_fills: tr.missedLimitFills,
    maker_fill_ratio_pct: makerRatio,
    maker_fee_savings_usd: Number(feeSavingsD.toFixed(2)),
    longest_win_streak: tr.longestWinStreak,
    longest_loss_streak: tr.longestLossStreak,
  };
}

export function simulateSingleRealisticTrade(inp: SingleTradeSimInput): SingleTradeSimOutput {
  const {
    isBot5,
    curEq,
    initEq,
    peakEq,
    consecutiveLosses,
    regime,
    dayShockNegative,
    pathWrDrift,
    profile,
    pools,
    cfg,
    dynamicCompounding,
    candleMods,
    rng,
  } = inp;

  const mods = getRegimeModifiers(regime, cfg.dynamic_adaptation_enabled);
  const baseRiskFracD = new Decimal(String(cfg.risk_per_trade_pct)).div(100);
  const slDistPctD = new Decimal('0.012'); // ~1.20% avg ATR stop distance
  const maxLevD = new Decimal(String(cfg.max_leverage));

  // Real Binance USD-M Futures VIP0 fees: 2.0 bps Maker / 5.0 bps Taker (realistic without BNB burn assumption)
  const makerRateD = profile.zeroFriction
    ? new Decimal('0.0002')
    : Decimal.max(new Decimal('0.0002'), new Decimal(String(cfg.maker_fee_rate)));
  const takerRateD = profile.zeroFriction
    ? new Decimal('0.0002')
    : Decimal.max(new Decimal('0.0005'), new Decimal(String(cfg.taker_fee_rate)));

  // Active drawdown & consecutive loss bleed guard (NEON v2.0 survival throttling)
  const curDdPct = peakEq.gt(0) ? peakEq.minus(curEq).div(peakEq).mul(100).toNumber() : 0;
  let guardMultD = new Decimal('1.00');
  let throttledByGuard = false;
  if (cfg.auto_bleed_guard_enabled) {
    if (curDdPct >= 7.5 || consecutiveLosses >= 4) {
      guardMultD = new Decimal('0.30');
      throttledByGuard = true;
    } else if (curDdPct >= 4.0 || consecutiveLosses >= 2) {
      guardMultD = new Decimal('0.55');
      throttledByGuard = true;
    } else if (curDdPct >= 2.2) {
      guardMultD = new Decimal('0.80');
      throttledByGuard = true;
    }
  }

  // Decide entry order intent (Maker passive limit vs Taker market)
  const rawMakerProb = isBot5 ? profile.neon5MakerEntryProb : profile.neon6MakerEntryProb;
  const makerEntryProb = profile.zeroFriction
    ? 1.0
    : Math.min(0.78, Math.max(0.14, rawMakerProb + candleMods.makerEntryBoost));
  const attemptedMaker = rng() < makerEntryProb;

  // Win probability calibrated from live-shrunk bootstrap + epistemic path drift + Markov regime + toxic maker penalty
  const botWinOffset = isBot5 ? profile.neon5WinOffset : profile.neon6WinOffset;
  const shockPenalty = dayShockNegative ? -0.095 : 0;
  // Glosten-Milgrom Adverse Selection: passive limits that DO fill get run over slightly more often by informed flow
  const toxicMakerPenalty = !profile.zeroFriction && attemptedMaker ? -0.014 : 0;
  const winProb = Math.min(
    0.66,
    Math.max(
      0.20,
      pools.baseWinProb +
        pathWrDrift +
        botWinOffset +
        mods.winDelta +
        shockPenalty +
        candleMods.winDelta +
        toxicMakerPenalty
    )
  );
  const rawSignalWin = rng() < winProb;

  // Queue-survival check on passive Maker entries: fast winning breakouts run away unfilled
  const missedProb = isBot5 ? profile.missedWinLimitProb5 : profile.missedWinLimitProb6;
  let chaseTakerConverted = false;
  let actualEntryType: 'MAKER' | 'TAKER' = profile.zeroFriction
    ? 'MAKER'
    : attemptedMaker
    ? 'MAKER'
    : 'TAKER';

  if (!profile.zeroFriction && attemptedMaker && rawSignalWin && rng() < missedProb) {
    // 55% completely missed breakout; 45% late chase conversion to Taker Market order
    if (rng() < 0.55) {
      return {
        executed: false,
        missedWinLimit: true,
        chaseTakerConverted: false,
        stopHuntWickout: false,
        fatTailSlEvent: false,
        apiGlitchEvent: false,
        throttledByGuard,
        isWin: false,
        entryType: 'MAKER',
        exitType: 'MAKER',
        notionalD: new Decimal(0),
        rMultipleD: new Decimal(0),
        grossPnlD: new Decimal(0),
        feeUsdD: new Decimal(0),
        takerAltFeeD: new Decimal(0),
        slippageUsdD: new Decimal(0),
        fundingUsdD: new Decimal(0),
        adverseSelectionUsdD: new Decimal(0),
        netPnlD: new Decimal(0),
        exitReason: 'MISSED_LIMIT_FILL',
      };
    }
    chaseTakerConverted = true;
    actualEntryType = 'TAKER';
  }

  // Partial fill haircut on passive maker limits (78% - 100%, reflecting thin BBO queue exhaustion)
  const fillEfficiency =
    !profile.zeroFriction && actualEntryType === 'MAKER' ? 0.78 + rng() * 0.22 : 1.0;

  const riskBaseEq = dynamicCompounding ? curEq : initEq;
  const riskUsdD = riskBaseEq
    .mul(baseRiskFracD)
    .mul(new Decimal(String(mods.dynamicRiskMult)))
    .mul(guardMultD)
    .mul(new Decimal(String(fillEfficiency)));

  const rawNotionalD = riskUsdD.div(slDistPctD);
  const cappedNotionalD = Decimal.min(rawNotionalD, curEq.mul(maxLevD));
  const effRiskUsdD = cappedNotionalD.mul(slDistPctD);

  // Stop-hunt liquidity sweep: real Binance perp wicks stop out winning entries before reversing
  const stopHuntWickout =
    !profile.zeroFriction && rawSignalWin && rng() < mods.stopHuntProb;
  const effectiveWin = rawSignalWin && !stopHuntWickout;

  // Draw empirical R-multiple from Bayesian-blended Live Ledger (60%) / OHLCV Replay (40%) pool
  const useLivePool = !profile.zeroFriction && rng() < profile.liveLedgerBlendWeight;
  let rVal: number;
  let exitReason: string;
  let exitType: 'MAKER' | 'TAKER';

  if (effectiveWin) {
    const pool = useLivePool ? pools.liveWinRs : pools.ohlcvWinRs;
    const sampleWinR = pool[Math.floor(rng() * pool.length)];
    const roleRMult = isBot5 ? 1.04 : 0.92;
    const chasePenaltyR = chaseTakerConverted ? 0.16 : 0; // Late chase cuts R upside
    rVal = Math.max(0.08, Number((sampleWinR * mods.winRScale * roleRMult - chasePenaltyR).toFixed(2)));
    if (rVal >= 1.65) {
      exitReason = chaseTakerConverted ? 'CHASE_TP_LIMIT' : 'TP_LIMIT_HIT';
      exitType = 'MAKER';
    } else if (rVal >= 0.45) {
      exitReason = 'ATR_TRAIL_EXIT';
      exitType = profile.zeroFriction ? 'MAKER' : 'TAKER';
    } else {
      exitReason = 'BE_LOCK_SCRATCH';
      exitType = profile.zeroFriction ? 'MAKER' : 'TAKER';
    }
  } else if (stopHuntWickout) {
    rVal = -1.0;
    exitReason = 'STOP_HUNT_WICKOUT';
    exitType = 'TAKER';
  } else {
    const pool = useLivePool ? pools.liveLossRs : pools.ohlcvLossRs;
    const sampleLossR = pool[Math.floor(rng() * pool.length)];
    const shockLossScale = dayShockNegative && !profile.zeroFriction ? 1.16 : 1.0;
    rVal = -Number((sampleLossR * shockLossScale * candleMods.lossRScale).toFixed(2));
    if (Math.abs(rVal) <= 0.45) {
      exitReason = 'STALE_12H_SWEEP';
      exitType = profile.zeroFriction ? 'MAKER' : 'TAKER';
    } else {
      exitReason = 'PROTECTIVE_SL_TAKER';
      exitType = profile.zeroFriction ? 'MAKER' : 'TAKER';
    }
  }

  const rMultipleD = new Decimal(String(rVal));
  const grossPnlD = effRiskUsdD.mul(rMultipleD);

  // Exact Decimal Exchange Fees (Entry leg + Exit leg)
  const entryFeeRateD = actualEntryType === 'MAKER' ? makerRateD : takerRateD;
  const exitFeeRateD = exitType === 'MAKER' ? makerRateD : takerRateD;
  let feeUsdD = cappedNotionalD.mul(entryFeeRateD.plus(exitFeeRateD));
  const takerAltFeeD = cappedNotionalD.mul(takerRateD).mul(2);

  // Exact Decimal Microstructure Slippage, Adverse Selection Markout, API Hazard & 8h Funding
  let slippageUsdD = new Decimal(0);
  let fundingUsdD = new Decimal(0);
  let adverseSelectionUsdD = new Decimal(0);
  let fatTailSlEvent = false;
  let apiGlitchEvent = false;

  if (!profile.zeroFriction) {
    // 1. Entry slippage: spread + REST latency drift OR toxic maker markout OR chase slippage
    let entrySlipBps = 0;
    if (chaseTakerConverted) {
      entrySlipBps = mods.entrySpreadBps + 2.5 + rng() * 3.0;
      adverseSelectionUsdD = adverseSelectionUsdD.plus(
        cappedNotionalD.mul(new Decimal(String((2.5 + rng() * 2.5) / 10000)))
      );
    } else if (actualEntryType === 'TAKER') {
      entrySlipBps = mods.entrySpreadBps * (0.8 + rng() * 0.45);
    } else {
      // Filled passive maker limit experiences post-fill adverse markout (~1.0 bps)
      const markoutBps = 0.7 + rng() * 0.7;
      entrySlipBps = markoutBps;
      adverseSelectionUsdD = adverseSelectionUsdD.plus(
        cappedNotionalD.mul(new Decimal(String(markoutBps / 10000)))
      );
    }

    // 2. Exit slippage: lognormal-skewed SL slippage + fat-tail liquidation cascade jump
    let exitSlipBps = 0;
    if (exitReason === 'PROTECTIVE_SL_TAKER' || exitReason === 'STOP_HUNT_WICKOUT') {
      const logNormJitter = Math.exp(0.24 * sampleStandardNormal(rng));
      exitSlipBps = mods.slSlippageBps * candleMods.slSlipScale * Math.min(2.1, Math.max(0.7, logNormJitter));
      if (rng() < mods.fatTailProb) {
        fatTailSlEvent = true;
        exitSlipBps += mods.fatTailJumpBps * (0.65 + rng() * 0.75);
      }
    } else if (exitType === 'TAKER') {
      exitSlipBps = mods.entrySpreadBps * (0.85 + rng() * 0.35);
    }

    // 3. Exchange API / WebSocket / 429 Rate-limit delay hazard (1.2% of live trades)
    if (rng() < 0.012) {
      apiGlitchEvent = true;
      exitSlipBps += 4.5 + rng() * 6.0;
    }

    slippageUsdD = cappedNotionalD.mul(new Decimal(String((entrySlipBps + exitSlipBps) / 10000)));

    // 4. Discrete 8h UTC Perpetual Funding crossings (00:00 / 08:00 / 16:00 UTC)
    // Avg hold ~1h–10h => probability of crossing 0, 1, or 2 discrete 8h boundaries
    const holdHours = isBot5 ? 1.5 + rng() * 9.5 : 0.8 + rng() * 6.0;
    const baseCrossings = Math.floor(holdHours / 8);
    const extraCross = rng() < (holdHours % 8) / 8 ? 1 : 0;
    const fundingCrossings = baseCrossings + extraCross;
    if (fundingCrossings > 0) {
      // Skewed crowded funding (78% paying crowd carry, 22% small counter-crowd rebate)
      const fundingSign = rng() < 0.78 ? 1 : -0.35;
      const fundingBps = mods.fundingPer8hBps * (0.7 + rng() * 0.9) * fundingSign * fundingCrossings;
      fundingUsdD = cappedNotionalD.mul(new Decimal(String(fundingBps / 10000)));
    }
  }

  let netPnlD = grossPnlD.minus(feeUsdD).minus(slippageUsdD).minus(fundingUsdD);

  // 5. Hard Isolated Maintenance Margin Liquidation Check (0.50% Binance clearance fee)
  if (!profile.zeroFriction && netPnlD.lt(0)) {
    const isolatedMarginD = curEq.mul('0.45');
    if (netPnlD.abs().gt(isolatedMarginD.mul('0.90'))) {
      const liqFeeD = cappedNotionalD.mul('0.005');
      feeUsdD = feeUsdD.plus(liqFeeD);
      netPnlD = netPnlD.minus(liqFeeD);
      exitReason = 'MARGIN_LIQUIDATION';
    }
  }

  return {
    executed: true,
    missedWinLimit: false,
    chaseTakerConverted,
    stopHuntWickout,
    fatTailSlEvent,
    apiGlitchEvent,
    throttledByGuard,
    isWin: netPnlD.gt(0),
    entryType: actualEntryType,
    exitType,
    notionalD: cappedNotionalD,
    rMultipleD,
    grossPnlD,
    feeUsdD,
    takerAltFeeD,
    slippageUsdD,
    fundingUsdD,
    adverseSelectionUsdD,
    netPnlD,
    exitReason,
  };
}
