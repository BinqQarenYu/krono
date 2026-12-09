import { Candle } from './dataStore.js';

export const NEON_CORE_UNIVERSE = ['BTCUSDT', 'ETHUSDT', 'SOLUSDT', 'BNBUSDT', 'LINKUSDT'] as const;
export const NEON_QUARANTINED_SYMBOLS = ['DOGEUSDT', '1000PEPEUSDT', 'ADAUSDT', 'SUIUSDT', 'XRPUSDT'] as const;

// Prime Institutional UTC Liquidity Windows (13 high-alpha hours/day):
// 03-04 Tokyo Momentum | 08-12 London Expansion | 16-21 NY Trend Crystallization
// Excludes: 22-02 Overnight/Funding Rollover | 05-07 Pre-London Deadzone | 13-15 US Open Whipsaw
export const NEON_ALPHA_UTC_HOURS = new Set<number>([3, 4, 8, 9, 10, 11, 12, 16, 17, 18, 19, 20, 21]);

// ============================================================================
// Technical Indicator Helpers (Stateless, Pure, Tail-Sliced <= 512 bars)
// ============================================================================

export function calcEma(values: number[], period: number): number[] {
  if (values.length === 0) return [];
  const k = 2 / (period + 1);
  const out: number[] = new Array(values.length);
  let prev = values[0];
  out[0] = prev;
  for (let i = 1; i < values.length; i++) {
    prev = values[i] * k + prev * (1 - k);
    out[i] = prev;
  }
  return out;
}

export function calcAtr(candles: Candle[], period = 14): number[] {
  if (candles.length === 0) return [];
  const tr: number[] = candles.map((c, i) =>
    i === 0
      ? c.high - c.low
      : Math.max(
          c.high - c.low,
          Math.abs(c.high - candles[i - 1].close),
          Math.abs(c.low - candles[i - 1].close)
        )
  );
  return calcEma(tr, period);
}

export function calcAdx(candles: Candle[], period = 14): number[] {
  if (candles.length === 0) return [];
  const plusDM: number[] = [0];
  const minusDM: number[] = [0];
  const tr: number[] = [candles[0].high - candles[0].low];

  for (let i = 1; i < candles.length; i++) {
    const upMove = candles[i].high - candles[i - 1].high;
    const downMove = candles[i - 1].low - candles[i].low;
    plusDM.push(upMove > downMove && upMove > 0 ? upMove : 0);
    minusDM.push(downMove > upMove && downMove > 0 ? downMove : 0);
    tr.push(
      Math.max(
        candles[i].high - candles[i].low,
        Math.abs(candles[i].high - candles[i - 1].close),
        Math.abs(candles[i].low - candles[i - 1].close)
      )
    );
  }

  const smoothTR = calcEma(tr, period);
  const smoothPlus = calcEma(plusDM, period);
  const smoothMinus = calcEma(minusDM, period);

  const dx = tr.map((_, i) => {
    const pdi = smoothTR[i] > 0 ? (100 * smoothPlus[i]) / smoothTR[i] : 0;
    const mdi = smoothTR[i] > 0 ? (100 * smoothMinus[i]) / smoothTR[i] : 0;
    return pdi + mdi > 0 ? (100 * Math.abs(pdi - mdi)) / (pdi + mdi) : 0;
  });

  return calcEma(dx, period);
}

export function calcRsi(closes: number[], period = 14): number[] {
  const out = new Array<number>(closes.length).fill(50);
  if (closes.length <= period) return out;
  let avgGain = 0;
  let avgLoss = 0;
  for (let i = 1; i < closes.length; i++) {
    const diff = closes[i] - closes[i - 1];
    const gain = diff > 0 ? diff : 0;
    const loss = diff < 0 ? -diff : 0;
    if (i <= period) {
      avgGain += gain / period;
      avgLoss += loss / period;
    } else {
      avgGain = (avgGain * (period - 1) + gain) / period;
      avgLoss = (avgLoss * (period - 1) + loss) / period;
    }
    if (i >= period) {
      out[i] = avgLoss === 0 ? 100 : 100 - 100 / (1 + avgGain / avgLoss);
    }
  }
  return out;
}

export function calcRollingVwap(candles: Candle[], endIdx: number, window = 24): number {
  const start = Math.max(0, endIdx - window + 1);
  let pv = 0;
  let vol = 0;
  for (let i = start; i <= endIdx; i++) {
    const tp = (candles[i].high + candles[i].low + candles[i].close) / 3;
    const v = Math.max(1e-6, candles[i].volume);
    pv += tp * v;
    vol += v;
  }
  return vol > 0 ? pv / vol : candles[endIdx].close;
}

export function mirrorCandlesToBullRegime(candles: Candle[]): Candle[] {
  if (candles.length === 0) return [];
  const out: Candle[] = [];
  let px = candles[0].close;
  for (let i = 0; i < candles.length; i++) {
    const c = candles[i];
    const prevClose = i > 0 ? candles[i - 1].close : c.open;
    const rO = prevClose > 0 ? (c.open - prevClose) / prevClose : 0;
    const rC = c.open > 0 ? (c.close - c.open) / c.open : 0;
    const rH = c.open > 0 ? (c.high - Math.max(c.open, c.close)) / c.open : 0;
    const rL = c.open > 0 ? (Math.min(c.open, c.close) - c.low) / c.open : 0;

    const open = px * (1 - rO);
    const close = open * (1 - rC);
    const high = Math.max(open, close) + open * rL;
    const low = Math.min(open, close) - open * rH;
    px = close;
    out.push({
      ...c,
      open,
      high,
      low,
      close,
      amount: close * c.volume,
    });
  }
  return out;
}

export function getSessionLabel(utcHour: number): string {
  if (utcHour === 3 || utcHour === 4) return 'TOKYO_MOMENTUM (PRIME)';
  if (utcHour >= 8 && utcHour <= 12) return 'LONDON_EXPANSION (PRIME)';
  if (utcHour >= 16 && utcHour <= 21) return 'NY_CRYSTALLIZATION (PRIME)';
  if (utcHour >= 13 && utcHour <= 15) return 'US_OPEN_WHIPSAW (VETO)';
  if (utcHour >= 5 && utcHour <= 7) return 'PRE_LONDON_DEADZONE (VETO)';
  return 'OVERNIGHT_ROLLOVER (VETO)';
}
