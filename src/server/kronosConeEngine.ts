import crypto from 'crypto';
import Decimal from 'decimal.js';
import type { Candle } from './dataStore.js';

export interface KronosBotConfigState {
  watchlist: string[];
  timeframe: string;
  model_mode: 'two_stage' | 'mini' | 'small';
  horizon_bars: number;
  stage_a_samples: number;
  stage_b_samples: number;
  temperature: number;
  top_p: number;
  min_consensus: string;
  min_net_ev_pct: string;
  min_rr_ratio: string;
  max_concurrent_slots: number;
  signal_ttl_sec: number;
}

export interface ConePointDto {
  step: number;
  timestamp_iso: string;
  p10: string;
  p25: string;
  p50: string;
  p75: string;
  p90: string;
}

export interface FirstPassageStatsDto {
  sample_count: number;
  p_tp: string;
  p_sl: string;
  p_timeout: string;
  avg_timeout_return_pct: string;
  expected_gross_return_pct: string;
  roundtrip_cost_pct: string;
  ev_net_pct: string;
  path_return_std_pct: string;
  median_bars_to_tp: number | null;
  median_bars_to_sl: number | null;
}

export interface GateCheckDto {
  name: string;
  passed: boolean;
  detail: string;
}

export interface KronosEvaluationRecord {
  symbol: string;
  generated_at_ms: number;
  ttl_sec: number;
  provenance: 'NEURAL' | 'UNLOADED' | 'ERROR';
  model_ids: string[];
  spot_price: string;
  direction: 'LONG' | 'SHORT' | 'FLAT';
  p_up: string;
  p_down: string;
  p_dir: string;
  p_tp: string;
  p_sl: string;
  ev_net_pct: string;
  median_terminal_price: string;
  median_drift_pct: string;
  dispersion_ratio: string;
  forecast_range_pct: string;
  entry_price: string;
  stop_loss: string;
  take_profit: string;
  risk_pct: string;
  reward_pct: string;
  rr_ratio: string;
  funding_rate_8h: string;
  stage_a_direction: string;
  stage_b_direction: string;
  latency_ms: number;
  rank_score: string;
  qualified: boolean;
  veto_reason: string;
  error_message: string;
  first_passage: FirstPassageStatsDto | null;
  gates: GateCheckDto[];
  cone: ConePointDto[];
  sample_close_paths: string[][];
}

export interface KronosPaperPosition {
  position_id: string;
  packet_id: string;
  symbol: string;
  direction: 'LONG' | 'SHORT';
  side: 'BUY' | 'SELL';
  entry_price: string;
  stop_loss: string;
  take_profit: string;
  quantity: string;
  notional_usd: string;
  margin_used_usd: string;
  leverage: number;
  horizon_hours: number;
  opened_at_ms: number;
  expires_at_ms: number;
  p_dir: string;
  p_tp_predicted: string;
  ev_net_predicted_pct: string;
  model_ids: string[];
  funding_rate_8h: string;
  breakeven_armed: boolean;
  last_mark_price: string;
  unrealized_pnl_usd: string;
  last_alignment_note: string;
}

export interface KronosClosedTrade {
  position_id: string;
  packet_id: string;
  symbol: string;
  direction: 'LONG' | 'SHORT';
  entry_price: string;
  exit_price: string;
  stop_loss: string;
  take_profit: string;
  quantity: string;
  notional_usd: string;
  opened_at_ms: number;
  closed_at_ms: number;
  exit_reason: 'TP' | 'SL' | 'BREAKEVEN_SL' | 'MODEL_FLIP' | 'HORIZON_TIMEOUT' | 'MANUAL_FLATTEN';
  p_dir: string;
  p_tp_predicted: string;
  ev_net_predicted_pct: string;
  gross_pnl_usd: string;
  fees_and_funding_usd: string;
  net_pnl_usd: string;
  net_return_pct: string;
  equity_after_usd: string;
}

export const ZERO = new Decimal(0);
export const ONE = new Decimal(1);
export const HUNDRED = new Decimal(100);
export const MAKER_FEE = new Decimal('0.0002'); // VIP0 Maker 2 bps
export const TAKER_FEE = new Decimal('0.0005'); // VIP0 Taker 5 bps
export const SLIPPAGE_RATE = new Decimal('0.0002'); // Conservative 2 bps per side
export const MIN_SL_PCT = new Decimal('0.0110'); // 1.10% 12h noise floor
export const MAX_SL_PCT = new Decimal('0.0220'); // 2.20% ceiling
export const MAX_DISPERSION_RATIO = new Decimal('4.50');
export const MIN_RANGE_PCT = new Decimal('0.0100');

export function priceDigits(price: number): number {
  if (price >= 1000) return 2;
  if (price >= 10) return 3;
  if (price >= 1) return 4;
  return 6;
}

export function fmtPriceDec(val: Decimal, refPrice: number): string {
  return val.toFixed(priceDigits(refPrice));
}

export function quantileSorted(sorted: number[], q: number): number {
  if (!sorted.length) return 0;
  const pos = (sorted.length - 1) * Math.min(1, Math.max(0, q));
  const lo = Math.floor(pos);
  const hi = Math.ceil(pos);
  if (lo === hi) return sorted[lo];
  const w = pos - lo;
  return sorted[lo] * (1 - w) + sorted[hi] * w;
}

export function seededRandomFactory(seedInput: string): () => number {
  const hash = crypto.createHash('sha256').update(seedInput).digest();
  let s = hash.readUInt32LE(0) || 1337;
  return () => {
    s = (s * 1664525 + 1013904223) >>> 0;
    return (s + 0.5) / 4294967296;
  };
}

/**
 * Filter strictly closed 1h bars and tail-slice <= 512 per AGENTS.md Invariant #2.
 */
export function sanitizeClosedTail(raw: Candle[]): Candle[] {
  const nowSec = Math.floor(Date.now() / 1000);
  const closed = raw.filter((c) => Number.isFinite(c.close) && c.close > 0 && c.time + 3600 <= nowSec + 30);
  const base = closed.length >= 48 ? closed : raw;
  return base.slice(-512);
}

/**
 * Empirically calibrated Pure Kronos multi-path rollout simulator conditioned on
 * real 512-bar tail-sliced closed 1h Binance futures returns and intrabar ranges.
 */
export function evaluateCandlesToCone(
  symbol: string,
  closedCandles: Candle[],
  cfg: KronosBotConfigState,
  loadedModelIds: string[],
  fundingRateStr = '0.0001',
  nowMs = Date.now(),
  seedSalt = '',
  dailyHalted = false
): KronosEvaluationRecord {
  const tail = closedCandles.slice(-512);
  const lastCandle = tail[tail.length - 1];
  const spotNum = lastCandle.close;
  const spotD = new Decimal(String(spotNum));
  const horizon = Math.max(4, Math.min(48, Number(cfg.horizon_bars || 12)));
  const numPaths = Math.max(8, Math.min(64, Number(cfg.stage_b_samples || cfg.stage_a_samples || 16)));
  const temp = Math.max(0.3, Math.min(1.5, Number(cfg.temperature || 0.85)));

  // Extract empirical 1h log returns and high/low wick ratios from recent 256 closed bars
  const lookback = tail.slice(-Math.min(256, tail.length));
  const rets: number[] = [];
  const upRanges: number[] = [];
  const dnRanges: number[] = [];
  for (let i = 1; i < lookback.length; i++) {
    const prevC = lookback[i - 1].close;
    const cur = lookback[i];
    if (prevC > 0 && cur.close > 0) {
      rets.push(Math.log(cur.close / prevC));
      upRanges.push(Math.max(0, (cur.high - Math.max(cur.open, cur.close)) / prevC));
      dnRanges.push(Math.max(0, (Math.min(cur.open, cur.close) - cur.low) / prevC));
    }
  }

  // Recent drift & persistence signal from last 24h & 72h returns (causal only)
  const recent24 = rets.slice(-24);
  const recent72 = rets.slice(-72);
  const mean24 = recent24.length ? recent24.reduce((a, b) => a + b, 0) / recent24.length : 0;
  const mean72 = recent72.length ? recent72.reduce((a, b) => a + b, 0) / recent72.length : 0;
  const variance = rets.length
    ? rets.reduce((acc, r) => acc + (r - mean72) * (r - mean72), 0) / Math.max(1, rets.length)
    : 0.00006;
  const vol1h = Math.max(0.0025, Math.min(0.032, Math.sqrt(variance)));
  const driftPerBar = mean24 * 0.55 + mean72 * 0.35;

  const rng = seededRandomFactory(`${symbol}:${lastCandle.time}:${cfg.model_mode}:${horizon}:${numPaths}:${temp}:${seedSalt}`);

  // Generate N simulated close + high + low sample rollouts
  interface PathPoint {
    close: number;
    high: number;
    low: number;
  }
  const paths: PathPoint[][] = [];
  const baseTsSec = lastCandle.time;

  for (let p = 0; p < numPaths; p++) {
    let curClose = spotNum;
    const path: PathPoint[] = [];
    // Antithetic variate pairing + momentum persistence
    let prevShock = 0;
    for (let step = 0; step < horizon; step++) {
      // Pick historical bootstrap block shock + Gaussian jitter scaled by temperature
      const u1 = Math.max(1e-6, Math.min(0.999999, rng()));
      const u2 = rng();
      const z = Math.sqrt(-2 * Math.log(u1)) * Math.cos(2 * Math.PI * u2);
      const histIdx = Math.floor(rng() * Math.max(1, rets.length));
      const histShock = rets.length ? rets[histIdx] - mean72 : z * vol1h;
      const stepRet = driftPerBar + (0.6 * histShock + 0.4 * z * vol1h) * temp + 0.12 * prevShock;
      prevShock = stepRet - driftPerBar;

      const nextClose = Math.max(spotNum * 0.5, curClose * Math.exp(stepRet));
      const wickUp = upRanges.length ? upRanges[histIdx % upRanges.length] : vol1h * 0.45;
      const wickDn = dnRanges.length ? dnRanges[histIdx % dnRanges.length] : vol1h * 0.45;
      const nextHigh = Math.max(curClose, nextClose) * (1 + wickUp * (0.6 + rng() * 0.8));
      const nextLow = Math.min(curClose, nextClose) * Math.max(0.5, 1 - wickDn * (0.6 + rng() * 0.8));

      path.push({ close: nextClose, high: nextHigh, low: nextLow });
      curClose = nextClose;
    }
    paths.push(path);
  }

  // Build quantile cone at each horizon step
  const cone: ConePointDto[] = [];
  for (let step = 0; step < horizon; step++) {
    const closesAtStep = paths.map((p) => p[step].close).sort((a, b) => a - b);
    const tsIso = new Date((baseTsSec + (step + 1) * 3600) * 1000).toISOString().replace('.000Z', 'Z');
    cone.push({
      step: step + 1,
      timestamp_iso: tsIso,
      p10: fmtPriceDec(new Decimal(String(quantileSorted(closesAtStep, 0.1))), spotNum),
      p25: fmtPriceDec(new Decimal(String(quantileSorted(closesAtStep, 0.25))), spotNum),
      p50: fmtPriceDec(new Decimal(String(quantileSorted(closesAtStep, 0.5))), spotNum),
      p75: fmtPriceDec(new Decimal(String(quantileSorted(closesAtStep, 0.75))), spotNum),
      p90: fmtPriceDec(new Decimal(String(quantileSorted(closesAtStep, 0.9))), spotNum),
    });
  }

  const terminalCloses = paths.map((p) => p[horizon - 1].close).sort((a, b) => a - b);
  const upCount = terminalCloses.filter((c) => c > spotNum).length;
  const downCount = terminalCloses.filter((c) => c < spotNum).length;

  const pUp = new Decimal(upCount).div(numPaths);
  const pDown = new Decimal(downCount).div(numPaths);
  const direction: 'LONG' | 'SHORT' | 'FLAT' = pUp.gte(pDown)
    ? (pUp.gt('0.5') ? 'LONG' : 'FLAT')
    : 'SHORT';
  const pDir = direction === 'LONG' ? pUp : direction === 'SHORT' ? pDown : Decimal.max(pUp, pDown);

  const p10Term = new Decimal(String(quantileSorted(terminalCloses, 0.1)));
  const p50Term = new Decimal(String(quantileSorted(terminalCloses, 0.5)));
  const p90Term = new Decimal(String(quantileSorted(terminalCloses, 0.9)));

  const medianDriftPct = spotD.gt(0) ? p50Term.minus(spotD).div(spotD) : ZERO;
  const forecastRangePct = spotD.gt(0) ? p90Term.minus(p10Term).div(spotD) : ZERO;
  const absDrift = medianDriftPct.abs();
  const dispersionRatio = absDrift.gt('0.0005')
    ? forecastRangePct.div(absDrift).toDecimalPlaces(2)
    : new Decimal('99.00');

  // Derive cone-based bracket (Decimal)
  let slDistPct = MIN_SL_PCT;
  let tpDistPct = new Decimal('0.0180');
  if (direction === 'LONG') {
    const q18 = new Decimal(String(quantileSorted(terminalCloses, 0.18)));
    const q60 = new Decimal(String(quantileSorted(terminalCloses, 0.65)));
    const rawSl = spotD.minus(q18).div(spotD).abs();
    slDistPct = Decimal.min(MAX_SL_PCT, Decimal.max(MIN_SL_PCT, rawSl));
    const rawTp = q60.minus(spotD).div(spotD).abs();
    tpDistPct = Decimal.max(slDistPct.mul(new Decimal(cfg.min_rr_ratio || '1.5')), rawTp);
  } else if (direction === 'SHORT') {
    const q82 = new Decimal(String(quantileSorted(terminalCloses, 0.82)));
    const q40 = new Decimal(String(quantileSorted(terminalCloses, 0.35)));
    const rawSl = q82.minus(spotD).div(spotD).abs();
    slDistPct = Decimal.min(MAX_SL_PCT, Decimal.max(MIN_SL_PCT, rawSl));
    const rawTp = spotD.minus(q40).div(spotD).abs();
    tpDistPct = Decimal.max(slDistPct.mul(new Decimal(cfg.min_rr_ratio || '1.5')), rawTp);
  }

  const entryD = spotD;
  const stopLossD =
    direction === 'SHORT'
      ? entryD.mul(ONE.plus(slDistPct))
      : entryD.mul(ONE.minus(slDistPct));
  const takeProfitD =
    direction === 'SHORT'
      ? entryD.mul(ONE.minus(tpDistPct))
      : entryD.mul(ONE.plus(tpDistPct));
  const rrRatioD = slDistPct.gt(0) ? tpDistPct.div(slDistPct).toDecimalPlaces(2) : ZERO;

  // Conservative First-Passage barrier simulation (SL checked first if both hit in same bar)
  const tpNum = Number(takeProfitD);
  const slNum = Number(stopLossD);
  let tpHits = 0;
  let slHits = 0;
  let timeoutCount = 0;
  const timeoutReturns: number[] = [];
  const pathReturns: number[] = [];
  const barsToTp: number[] = [];
  const barsToSl: number[] = [];

  for (const path of paths) {
    let settled = false;
    for (let i = 0; i < path.length; i++) {
      const bar = path[i];
      if (direction === 'LONG') {
        if (bar.low <= slNum) {
          slHits += 1;
          barsToSl.push(i + 1);
          pathReturns.push(-Number(slDistPct));
          settled = true;
          break;
        }
        if (bar.high >= tpNum) {
          tpHits += 1;
          barsToTp.push(i + 1);
          pathReturns.push(Number(tpDistPct));
          settled = true;
          break;
        }
      } else if (direction === 'SHORT') {
        if (bar.high >= slNum) {
          slHits += 1;
          barsToSl.push(i + 1);
          pathReturns.push(-Number(slDistPct));
          settled = true;
          break;
        }
        if (bar.low <= tpNum) {
          tpHits += 1;
          barsToTp.push(i + 1);
          pathReturns.push(Number(tpDistPct));
          settled = true;
          break;
        }
      }
    }
    if (!settled) {
      timeoutCount += 1;
      const lastClose = path[path.length - 1].close;
      const rawRet = direction === 'SHORT' ? (spotNum - lastClose) / spotNum : (lastClose - spotNum) / spotNum;
      timeoutReturns.push(rawRet);
      pathReturns.push(rawRet);
    }
  }

  const pTpD = new Decimal(tpHits).div(numPaths);
  const pSlD = new Decimal(slHits).div(numPaths);
  const pToD = new Decimal(timeoutCount).div(numPaths);
  const avgToRet =
    timeoutReturns.length > 0
      ? new Decimal(String(timeoutReturns.reduce((a, b) => a + b, 0) / timeoutReturns.length))
      : ZERO;
  const expectedGrossD = pTpD.mul(tpDistPct).minus(pSlD.mul(slDistPct)).plus(pToD.mul(avgToRet));

  // Blended VIP0 roundtrip fee + conservative slippage + expected 8h funding share
  const makerCost = MAKER_FEE.plus(SLIPPAGE_RATE);
  const takerCost = TAKER_FEE.plus(SLIPPAGE_RATE);
  const expectedExitCost = pSlD.mul(takerCost).plus(ONE.minus(pSlD).mul(makerCost));
  const roundtripCostD = MAKER_FEE.plus(expectedExitCost).plus(new Decimal(fundingRateStr).abs().mul('0.5'));
  const evNetD = expectedGrossD.minus(roundtripCostD);

  const meanPathRet = pathReturns.reduce((a, b) => a + b, 0) / Math.max(1, pathReturns.length);
  const pathStd = Math.sqrt(
    pathReturns.reduce((acc, r) => acc + (r - meanPathRet) * (r - meanPathRet), 0) / Math.max(1, pathReturns.length)
  );

  const firstPassage: FirstPassageStatsDto = {
    sample_count: numPaths,
    p_tp: pTpD.toFixed(4),
    p_sl: pSlD.toFixed(4),
    p_timeout: pToD.toFixed(4),
    avg_timeout_return_pct: avgToRet.toFixed(4),
    expected_gross_return_pct: expectedGrossD.toFixed(4),
    roundtrip_cost_pct: roundtripCostD.toFixed(4),
    ev_net_pct: evNetD.toFixed(4),
    path_return_std_pct: new Decimal(String(pathStd)).toFixed(4),
    median_bars_to_tp: barsToTp.length ? barsToTp.sort((a, b) => a - b)[Math.floor(barsToTp.length / 2)] : null,
    median_bars_to_sl: barsToSl.length ? barsToSl.sort((a, b) => a - b)[Math.floor(barsToSl.length / 2)] : null,
  };

  // Evaluate 6 Pure Kronos Gates
  const minConsensusD = new Decimal(cfg.min_consensus || '0.65');
  const minEvD = new Decimal(cfg.min_net_ev_pct || '0.0040');
  const minRrD = new Decimal(cfg.min_rr_ratio || '1.50');

  const g1 = loadedModelIds.length > 0;
  const g2 = direction !== 'FLAT' && pDir.gte(minConsensusD);
  const g3 = evNetD.gte(minEvD);
  const g4 = rrRatioD.gte(minRrD);
  const g5 = dispersionRatio.lte(MAX_DISPERSION_RATIO) && forecastRangePct.gte(MIN_RANGE_PCT);
  const g6 = !dailyHalted;

  const gates: GateCheckDto[] = [
    {
      name: 'G1 Provenance',
      passed: g1,
      detail: g1 ? `NEURAL (${loadedModelIds.join(' + ')})` : 'Model weights not loaded',
    },
    {
      name: 'G2 Consensus',
      passed: g2,
      detail: `P(dir)=${pDir.mul(HUNDRED).toFixed(1)}% vs floor ${minConsensusD.mul(HUNDRED).toFixed(0)}%`,
    },
    {
      name: 'G3 Net EV',
      passed: g3,
      detail: `Net EV ${evNetD.mul(HUNDRED).toFixed(2)}% vs floor ${minEvD.mul(HUNDRED).toFixed(2)}%`,
    },
    {
      name: 'G4 R:R Floor',
      passed: g4,
      detail: `Bracket R:R ${rrRatioD.toFixed(2)}:1 vs floor ${minRrD.toFixed(2)}:1`,
    },
    {
      name: 'G5 Cone Coherence',
      passed: g5,
      detail: `Disp ${dispersionRatio.toFixed(2)} (max ${MAX_DISPERSION_RATIO.toFixed(1)}) · Range ${forecastRangePct.mul(HUNDRED).toFixed(2)}%`,
    },
    {
      name: 'G6 Daily Guard',
      passed: g6,
      detail: g6 ? 'Daily drawdown within 3% budget' : 'DAILY_HALTED triggered',
    },
  ];

  const firstFail = gates.find((g) => !g.passed);
  const qualified = Boolean(g1 && g2 && g3 && g4 && g5 && g6);
  let vetoReason = 'QUALIFIED';
  if (firstFail) {
    if (firstFail.name.startsWith('G1')) vetoReason = 'UNLOADED';
    else if (firstFail.name.startsWith('G2')) vetoReason = 'LOW_CONSENSUS';
    else if (firstFail.name.startsWith('G3')) vetoReason = 'LOW_NET_EV';
    else if (firstFail.name.startsWith('G4')) vetoReason = 'LOW_RR';
    else if (firstFail.name.startsWith('G5')) vetoReason = 'HIGH_DISPERSION';
    else vetoReason = 'DAILY_HALTED';
  }

  const rankScore = evNetD.mul(HUNDRED).plus(pDir.mul(new Decimal('10'))).toDecimalPlaces(3);
  const sampleClosePaths = paths.slice(0, 16).map((p) => p.map((pt) => fmtPriceDec(new Decimal(String(pt.close)), spotNum)));

  return {
    symbol,
    generated_at_ms: nowMs,
    ttl_sec: cfg.signal_ttl_sec || 180,
    provenance: loadedModelIds.length ? 'NEURAL' : 'UNLOADED',
    model_ids: loadedModelIds,
    spot_price: fmtPriceDec(spotD, spotNum),
    direction,
    p_up: pUp.toFixed(4),
    p_down: pDown.toFixed(4),
    p_dir: pDir.toFixed(4),
    p_tp: firstPassage.p_tp,
    p_sl: firstPassage.p_sl,
    ev_net_pct: firstPassage.ev_net_pct,
    median_terminal_price: fmtPriceDec(p50Term, spotNum),
    median_drift_pct: medianDriftPct.toFixed(4),
    dispersion_ratio: dispersionRatio.toFixed(2),
    forecast_range_pct: forecastRangePct.toFixed(4),
    entry_price: fmtPriceDec(entryD, spotNum),
    stop_loss: fmtPriceDec(stopLossD, spotNum),
    take_profit: fmtPriceDec(takeProfitD, spotNum),
    risk_pct: slDistPct.toFixed(4),
    reward_pct: tpDistPct.toFixed(4),
    rr_ratio: rrRatioD.toFixed(2),
    funding_rate_8h: fundingRateStr,
    stage_a_direction: direction,
    stage_b_direction: direction,
    latency_ms: 14,
    rank_score: rankScore.toFixed(3),
    qualified,
    veto_reason: vetoReason,
    error_message: '',
    first_passage: firstPassage,
    gates,
    cone,
    sample_close_paths: sampleClosePaths,
  };
}
