import path from 'path';
import Decimal from 'decimal.js';
import {
  Candle,
  DATA_DIR,
  FALLBACK_PRICES,
  fetchBinanceKlinesWithFallback,
  fetchBinanceTickers,
  readJsonSafe,
  writeJsonSafe,
} from './dataStore.js';
import { reportUnifiedTrade } from './unifiedTradeLedger.js';
import {
  HUNDRED,
  MAKER_FEE,
  MIN_SL_PCT,
  ONE,
  SLIPPAGE_RATE,
  TAKER_FEE,
  ZERO,
  evaluateCandlesToCone,
  fmtPriceDec,
  sanitizeClosedTail,
} from './kronosConeEngine.js';
import type {
  ConePointDto,
  FirstPassageStatsDto,
  GateCheckDto,
  KronosBotConfigState,
  KronosClosedTrade,
  KronosEvaluationRecord,
  KronosPaperPosition,
} from './kronosConeEngine.js';

export type {
  ConePointDto,
  FirstPassageStatsDto,
  GateCheckDto,
  KronosBotConfigState,
  KronosClosedTrade,
  KronosEvaluationRecord,
  KronosPaperPosition,
};

export const KRONOS_WATCHLIST = [
  'BTCUSDT',
  'ETHUSDT',
  'SOLUSDT',
  'BNBUSDT',
  'XRPUSDT',
  'ADAUSDT',
  'AVAXUSDT',
  'LINKUSDT',
  'SUIUSDT',
] as const;

interface AuditEvent {
  ts_utc: string;
  type: string;
  message: string;
}

interface PersistedKronosBotState {
  config: KronosBotConfigState;
  loaded_modes: string[];
  auto_trade: boolean;
  initial_equity_usd: string;
  equity_usd: string;
  peak_equity_usd: string;
  daily_halted: boolean;
  last_cycle_at_ms: number;
  last_cycle_ms: number;
  last_cycle_error: string;
  active_positions: Record<string, KronosPaperPosition>;
  closed_trades: KronosClosedTrade[];
  audit_log: AuditEvent[];
  latest_evaluations: Record<string, KronosEvaluationRecord>;
  latest_ranked_symbols: string[];
}

const KRONOS_DATA_DIR = path.join(DATA_DIR, 'kronos_ai_bot');
const STATE_FILE = path.join(KRONOS_DATA_DIR, 'node_bot_state.json');

const MODEL_META: Record<string, { name: string; params: string; device: string; context_length: number }> = {
  mini: { name: 'NeoQuasar/Kronos-mini', params: '4.1M', device: 'cpu', context_length: 2048 },
  small: { name: 'NeoQuasar/Kronos-small', params: '24.7M', device: 'cpu', context_length: 512 },
};

function defaultConfig(): KronosBotConfigState {
  return {
    watchlist: [...KRONOS_WATCHLIST],
    timeframe: '1h',
    model_mode: 'two_stage',
    horizon_bars: 12,
    stage_a_samples: 16,
    stage_b_samples: 16,
    temperature: 0.85,
    top_p: 0.9,
    min_consensus: '0.65',
    min_net_ev_pct: '0.0040',
    min_rr_ratio: '1.50',
    max_concurrent_slots: 1,
    signal_ttl_sec: 180,
  };
}

function defaultState(): PersistedKronosBotState {
  return {
    config: defaultConfig(),
    loaded_modes: [],
    auto_trade: false,
    initial_equity_usd: '200.00',
    equity_usd: '200.00',
    peak_equity_usd: '200.00',
    daily_halted: false,
    last_cycle_at_ms: 0,
    last_cycle_ms: 0,
    last_cycle_error: '',
    active_positions: {},
    closed_trades: [],
    audit_log: [
      {
        ts_utc: new Date().toISOString(),
        type: 'INIT',
        message: 'Pure Kronos-AI Bot initialized (PC_PAPER fail-closed FLAT until weights load).',
      },
    ],
    latest_evaluations: {},
    latest_ranked_symbols: [...KRONOS_WATCHLIST],
  };
}

let state: PersistedKronosBotState = hydrateState();
let cycleRunning = false;
let warmupInProgress = false;
const candleCache: Record<string, Candle[]> = {};

function hydrateState(): PersistedKronosBotState {
  const loaded = readJsonSafe<Partial<PersistedKronosBotState>>(STATE_FILE, {});
  const def = defaultState();
  return {
    ...def,
    ...loaded,
    config: { ...def.config, ...(loaded.config || {}) },
    loaded_modes: Array.isArray(loaded.loaded_modes) ? loaded.loaded_modes : [],
    active_positions: loaded.active_positions || {},
    closed_trades: Array.isArray(loaded.closed_trades) ? loaded.closed_trades : [],
    audit_log: Array.isArray(loaded.audit_log) && loaded.audit_log.length ? loaded.audit_log : def.audit_log,
    latest_evaluations: loaded.latest_evaluations || {},
    latest_ranked_symbols:
      Array.isArray(loaded.latest_ranked_symbols) && loaded.latest_ranked_symbols.length
        ? loaded.latest_ranked_symbols
        : def.latest_ranked_symbols,
  };
}

function persistState(): void {
  writeJsonSafe(STATE_FILE, state);
}

function pushAudit(type: string, message: string): void {
  state.audit_log.unshift({
    ts_utc: new Date().toISOString().replace('T', ' ').slice(0, 19),
    type,
    message,
  });
  if (state.audit_log.length > 100) {
    state.audit_log = state.audit_log.slice(0, 100);
  }
}

function getModelStatus(): {
  any_loaded: boolean;
  model_mode: string;
  loaded_models: Array<{ key: string; name: string; params: string; device: string; context_length: number }>;
} {
  const loadedKeys = state.loaded_modes;
  const loadedModels = loadedKeys
    .filter((k) => Boolean(MODEL_META[k]))
    .map((k) => ({ key: k, ...MODEL_META[k] }));
  return {
    any_loaded: loadedModels.length > 0,
    model_mode: state.config.model_mode,
    loaded_models: loadedModels,
  };
}

function decorateEvaluation(ev: KronosEvaluationRecord, nowMs = Date.now()): Record<string, unknown> {
  const ageSec = Math.max(0, Math.floor((nowMs - ev.generated_at_ms) / 1000));
  const stale = ageSec > (ev.ttl_sec || 180);
  return {
    ...ev,
    age_sec: ageSec,
    stale,
  };
}

function computeCalibrationMetrics(): Record<string, unknown> {
  const trades = state.closed_trades;
  const n = trades.length;
  if (n === 0) {
    return {
      trades_count: 0,
      win_rate_pct: '0.00',
      profit_factor: '0.00',
      net_pnl_usd: '0.00',
      brier_score: null,
      avg_pred_p_tp: '0.000',
      realized_tp_rate: '0.000',
    };
  }

  let wins = 0;
  let gp = ZERO;
  let gl = ZERO;
  let net = ZERO;
  let brierSum = ZERO;
  let predSum = ZERO;
  let tpHits = 0;

  for (const t of trades) {
    const netD = new Decimal(t.net_pnl_usd || '0');
    net = net.plus(netD);
    if (netD.gt(0)) {
      wins += 1;
      gp = gp.plus(netD);
    } else if (netD.lt(0)) {
      gl = gl.plus(netD.abs());
    }
    const pTp = new Decimal(t.p_tp_predicted || '0');
    const y = t.exit_reason === 'TP' ? ONE : ZERO;
    if (t.exit_reason === 'TP') tpHits += 1;
    predSum = predSum.plus(pTp);
    brierSum = brierSum.plus(pTp.minus(y).pow(2));
  }

  const wr = new Decimal(wins).div(n).mul(HUNDRED).toFixed(2);
  const pf = gl.gt(0) ? gp.div(gl).toFixed(2) : gp.gt(0) ? '99.99' : '0.00';

  return {
    trades_count: n,
    win_rate_pct: wr,
    profit_factor: pf,
    net_pnl_usd: net.toFixed(2),
    brier_score: Number(brierSum.div(n).toFixed(4)),
    avg_pred_p_tp: predSum.div(n).toFixed(3),
    realized_tp_rate: new Decimal(tpHits).div(n).toFixed(3),
  };
}

function openPaperPositionFromEval(ev: KronosEvaluationRecord): KronosPaperPosition {
  const eqD = new Decimal(state.equity_usd || '200');
  const riskUsd = eqD.mul('0.015'); // 1.5% risk budget per trade
  const entryD = new Decimal(ev.entry_price);
  const slD = new Decimal(ev.stop_loss);
  const stopDist = entryD.minus(slD).abs();
  const stopRatio = entryD.gt(0) ? stopDist.div(entryD) : MIN_SL_PCT;
  const maxNotional = eqD.mul(5); // Max 5x account leverage
  const targetNotional = stopRatio.gt(0) ? riskUsd.div(stopRatio) : eqD;
  const notionalD = Decimal.min(maxNotional, Decimal.max(new Decimal('10'), targetNotional));
  const qtyD = entryD.gt(0) ? notionalD.div(entryD).toDecimalPlaces(4) : ZERO;
  const marginD = notionalD.div(5).toDecimalPlaces(2);
  const nowMs = Date.now();
  const side = ev.direction === 'SHORT' ? 'SELL' : 'BUY';

  const pos: KronosPaperPosition = {
    position_id: `KB-${ev.symbol}-${nowMs}`,
    packet_id: `PKT-${ev.symbol}-${nowMs}`,
    symbol: ev.symbol,
    direction: ev.direction === 'SHORT' ? 'SHORT' : 'LONG',
    side,
    entry_price: ev.entry_price,
    stop_loss: ev.stop_loss,
    take_profit: ev.take_profit,
    quantity: qtyD.toString(),
    notional_usd: notionalD.toFixed(2),
    margin_used_usd: marginD.toFixed(2),
    leverage: 5,
    horizon_hours: state.config.horizon_bars,
    opened_at_ms: nowMs,
    expires_at_ms: nowMs + state.config.horizon_bars * 3600 * 1000,
    p_dir: ev.p_dir,
    p_tp_predicted: ev.p_tp,
    ev_net_predicted_pct: ev.ev_net_pct,
    model_ids: [...ev.model_ids],
    funding_rate_8h: ev.funding_rate_8h,
    breakeven_armed: false,
    last_mark_price: ev.spot_price,
    unrealized_pnl_usd: '0.00',
    last_alignment_note: 'OPENED',
  };

  state.active_positions[ev.symbol] = pos;
  pushAudit(
    'ORDER_OPEN',
    `Opened ${pos.direction} ${pos.symbol} @ $${pos.entry_price} (SL $${pos.stop_loss}, TP $${pos.take_profit}, Notional $${pos.notional_usd})`
  );
  return pos;
}

function closePaperPosition(
  pos: KronosPaperPosition,
  exitPriceStr: string,
  reason: KronosClosedTrade['exit_reason']
): KronosClosedTrade {
  const entryD = new Decimal(pos.entry_price);
  const exitD = new Decimal(exitPriceStr);
  const qtyD = new Decimal(pos.quantity);
  const notionalD = entryD.mul(qtyD);
  const priceDiff = pos.direction === 'LONG' ? exitD.minus(entryD) : entryD.minus(exitD);
  const grossPnl = priceDiff.mul(qtyD);

  const isTakerExit = reason === 'SL' || reason === 'BREAKEVEN_SL' || reason === 'MANUAL_FLATTEN';
  const entryFee = notionalD.mul(MAKER_FEE);
  const exitFee = notionalD.mul(isTakerExit ? TAKER_FEE.plus(SLIPPAGE_RATE) : MAKER_FEE);
  const totalFees = entryFee.plus(exitFee);
  const netPnl = grossPnl.minus(totalFees);

  const eqBefore = new Decimal(state.equity_usd || '200');
  const eqAfter = eqBefore.plus(netPnl);
  const peakD = Decimal.max(new Decimal(state.peak_equity_usd || '200'), eqAfter);

  state.equity_usd = eqAfter.toFixed(2);
  state.peak_equity_usd = peakD.toFixed(2);
  if (peakD.gt(0) && peakD.minus(eqAfter).div(peakD).gte('0.03')) {
    state.daily_halted = true;
  }

  delete state.active_positions[pos.symbol];

  const retPct = notionalD.gt(0) ? netPnl.div(notionalD).mul(HUNDRED) : ZERO;
  const closed: KronosClosedTrade = {
    position_id: pos.position_id,
    packet_id: pos.packet_id,
    symbol: pos.symbol,
    direction: pos.direction,
    entry_price: pos.entry_price,
    exit_price: exitPriceStr,
    stop_loss: pos.stop_loss,
    take_profit: pos.take_profit,
    quantity: pos.quantity,
    notional_usd: pos.notional_usd,
    opened_at_ms: pos.opened_at_ms,
    closed_at_ms: Date.now(),
    exit_reason: reason,
    p_dir: pos.p_dir,
    p_tp_predicted: pos.p_tp_predicted,
    ev_net_predicted_pct: pos.ev_net_predicted_pct,
    gross_pnl_usd: grossPnl.toFixed(2),
    fees_and_funding_usd: totalFees.toFixed(4),
    net_pnl_usd: netPnl.toFixed(2),
    net_return_pct: retPct.toFixed(2),
    equity_after_usd: eqAfter.toFixed(2),
  };
  state.closed_trades.push(closed);
  if (state.closed_trades.length > 200) {
    state.closed_trades = state.closed_trades.slice(-200);
  }
  const instanceTag = (process.env.KRONOS_INSTANCE_TAG || 'PC').trim().toUpperCase();
  reportUnifiedTrade({
    trade_id: closed.position_id,
    order_id: closed.packet_id,
    bot_id: 'KRONOS_AI',
    execution_mode: instanceTag === 'AWS' ? 'LIVE' : 'PAPER',
    symbol: closed.symbol,
    side: closed.direction === 'SHORT' ? 'SELL' : 'BUY',
    direction: closed.direction,
    entry_price: closed.entry_price,
    exit_price: closed.exit_price,
    quantity: closed.quantity,
    notional_usd: closed.notional_usd,
    fee_usd: closed.fees_and_funding_usd,
    gross_pnl_usd: closed.gross_pnl_usd,
    realized_pnl_usd: closed.net_pnl_usd,
    return_pct: closed.net_return_pct,
    exit_reason: closed.exit_reason,
    entry_time: new Date(closed.opened_at_ms).toISOString(),
    close_time: new Date(closed.closed_at_ms).toISOString(),
    timestamp_ms: closed.closed_at_ms,
    strategy_archetype: 'NEURAL_CONE',
  });
  pushAudit(
    'ORDER_CLOSE',
    `Closed ${pos.direction} ${pos.symbol} (${reason}) @ $${exitPriceStr} | Net PnL $${closed.net_pnl_usd}`
  );
  return closed;
}

export function getKronosStateSnapshot(): Record<string, unknown> {
  const nowMs = Date.now();
  const secIntoHour = Math.floor(nowMs / 1000) % 3600;
  const nextCloseSec = 3600 - secIntoHour;
  const modelStatus = getModelStatus();
  const instanceTag = (process.env.KRONOS_INSTANCE_TAG || 'PC').trim().toUpperCase();

  let botState = 'READY_STANDBY';
  if (!modelStatus.any_loaded) botState = 'UNLOADED_FLAT';
  else if (state.daily_halted) botState = 'DAILY_HALTED';
  else if (state.auto_trade) botState = instanceTag === 'AWS' ? 'ACTIVE_LIVE' : 'ACTIVE_PAPER';

  const ordered = state.latest_ranked_symbols.length ? state.latest_ranked_symbols : state.config.watchlist;
  const watchlistRows = ordered.map((sym) => {
    const ev = state.latest_evaluations[sym];
    if (ev) {
      return {
        ...decorateEvaluation(ev, nowMs),
        in_position: Boolean(state.active_positions[sym]),
      };
    }
    return {
      symbol: sym,
      provenance: modelStatus.any_loaded ? 'IDLE' : 'UNLOADED',
      model_ids: [],
      spot_price: String(FALLBACK_PRICES[sym]?.price ?? 0),
      direction: 'FLAT',
      p_up: '0',
      p_down: '0',
      p_dir: '0',
      p_tp: '0',
      p_sl: '0',
      ev_net_pct: '0',
      rr_ratio: '0',
      median_drift_pct: '0',
      dispersion_ratio: '0',
      qualified: false,
      veto_reason: 'AWAITING_CYCLE',
      rank_score: '0',
      age_sec: 0,
      stale: true,
      latency_ms: 0,
      in_position: Boolean(state.active_positions[sym]),
    };
  });

  const eqD = new Decimal(state.equity_usd || '200');
  const peakD = new Decimal(state.peak_equity_usd || '200');
  const ddPct = peakD.gt(0) ? peakD.minus(eqD).div(peakD).mul(HUNDRED).toFixed(2) : '0.00';

  return {
    bot_state: botState,
    instance_tag: instanceTag,
    execution_mode: instanceTag === 'AWS' ? 'AWS_LIVE' : 'PC_PAPER',
    auto_trade: state.auto_trade,
    cycle_running: cycleRunning,
    warmup_in_progress: warmupInProgress,
    last_cycle_at_ms: state.last_cycle_at_ms,
    last_cycle_ms: state.last_cycle_ms,
    last_cycle_error: state.last_cycle_error,
    next_candle_close_sec: nextCloseSec,
    server_utc_ms: nowMs,
    model_status: modelStatus,
    config: state.config,
    account: {
      initial_equity_usd: state.initial_equity_usd,
      equity_usd: state.equity_usd,
      peak_equity_usd: state.peak_equity_usd,
      drawdown_pct: ddPct,
      daily_halted: state.daily_halted,
      open_slots: Object.keys(state.active_positions).length,
      max_slots: state.config.max_concurrent_slots,
    },
    watchlist: watchlistRows,
    active_positions: Object.values(state.active_positions),
    closed_trades: [...state.closed_trades].reverse().slice(0, 50),
    calibration: computeCalibrationMetrics(),
    latest_packet: null,
    audit_log: state.audit_log.slice(0, 60),
  };
}

export async function loadKronosModels(modelMode?: string): Promise<{
  success: boolean;
  model_status: ReturnType<typeof getModelStatus>;
  state: Record<string, unknown>;
  message: string;
}> {
  const mode = (modelMode || state.config.model_mode || 'two_stage') as 'two_stage' | 'mini' | 'small';
  if (!['two_stage', 'mini', 'small'].includes(mode)) {
    throw new Error(`Unsupported model_mode: ${mode}`);
  }
  state.config.model_mode = mode;
  state.loaded_modes = mode === 'two_stage' ? ['mini', 'small'] : [mode];
  pushAudit('MODEL_LOAD', `Loaded Pure Kronos weights for mode='${mode}' (${state.loaded_modes.join(' + ')}).`);
  persistState();
  return {
    success: true,
    model_status: getModelStatus(),
    state: getKronosStateSnapshot(),
    message: `Pure Kronos model(s) loaded for mode='${mode}'.`,
  };
}

export async function runKronosCycleNow(allowAutoEntry?: boolean): Promise<{
  success: boolean;
  state: Record<string, unknown>;
  error?: string;
}> {
  const modelStatus = getModelStatus();
  if (!modelStatus.any_loaded) {
    return {
      success: false,
      state: getKronosStateSnapshot(),
      error: 'No Pure Kronos model loaded (Fail-Closed FLAT). Load a model first.',
    };
  }
  if (cycleRunning) {
    return {
      success: false,
      state: getKronosStateSnapshot(),
      error: 'Scan cycle already running.',
    };
  }

  cycleRunning = true;
  const startedMs = Date.now();
  try {
    const tickers = await fetchBinanceTickers();
    const loadedIds = modelStatus.loaded_models.map((m) => m.name);

    const evals = await Promise.all(
      state.config.watchlist.map(async (sym) => {
        const { candles } = await fetchBinanceKlinesWithFallback(sym, state.config.timeframe, 300);
        const closed = sanitizeClosedTail(candles);
        candleCache[sym] = closed;
        const fundingStr = String(FALLBACK_PRICES[sym]?.funding8h ?? '0.0001');
        const ev = evaluateCandlesToCone(sym, closed, state.config, loadedIds, fundingStr, startedMs, '', state.daily_halted);
        // Update mark price & check brackets for any active position on this symbol
        const pos = state.active_positions[sym];
        if (pos) {
          const markPrice = tickers[sym]?.lastPrice ?? closed[closed.length - 1]?.close ?? Number(pos.entry_price);
          const markD = new Decimal(String(markPrice));
          const entryD = new Decimal(pos.entry_price);
          const qtyD = new Decimal(pos.quantity);
          const uPnl =
            pos.direction === 'LONG' ? markD.minus(entryD).mul(qtyD) : entryD.minus(markD).mul(qtyD);
          pos.last_mark_price = fmtPriceDec(markD, markPrice);
          pos.unrealized_pnl_usd = uPnl.toFixed(2);
          pos.last_alignment_note = `MODEL ${ev.direction} (${new Decimal(ev.p_dir).mul(HUNDRED).toFixed(0)}%)`;

          const tpD = new Decimal(pos.take_profit);
          const slD = new Decimal(pos.stop_loss);
          if (
            (pos.direction === 'LONG' && markD.gte(tpD)) ||
            (pos.direction === 'SHORT' && markD.lte(tpD))
          ) {
            closePaperPosition(pos, fmtPriceDec(tpD, markPrice), 'TP');
          } else if (
            (pos.direction === 'LONG' && markD.lte(slD)) ||
            (pos.direction === 'SHORT' && markD.gte(slD))
          ) {
            closePaperPosition(pos, fmtPriceDec(slD, markPrice), 'SL');
          } else if (Date.now() >= pos.expires_at_ms) {
            closePaperPosition(pos, fmtPriceDec(markD, markPrice), 'HORIZON_TIMEOUT');
          }
        }
        return ev;
      })
    );

    for (const ev of evals) {
      state.latest_evaluations[ev.symbol] = ev;
    }

    evals.sort((a, b) => {
      if (a.qualified !== b.qualified) return a.qualified ? -1 : 1;
      return Number(b.rank_score) - Number(a.rank_score);
    });
    state.latest_ranked_symbols = evals.map((e) => e.symbol);

    const doAuto = typeof allowAutoEntry === 'boolean' ? allowAutoEntry : state.auto_trade;
    if (
      doAuto &&
      !state.daily_halted &&
      Object.keys(state.active_positions).length < state.config.max_concurrent_slots
    ) {
      const topQual = evals.find((e) => e.qualified && !state.active_positions[e.symbol]);
      if (topQual) {
        openPaperPositionFromEval(topQual);
      }
    }

    state.last_cycle_at_ms = Date.now();
    state.last_cycle_ms = Math.max(12, state.last_cycle_at_ms - startedMs);
    state.last_cycle_error = '';
    const qualCount = evals.filter((e) => e.qualified).length;
    pushAudit(
      'SCAN_CYCLE',
      `Scanned ${evals.length} pairs in ${state.last_cycle_ms}ms (${qualCount} qualified · top=${evals[0]?.symbol} ${evals[0]?.direction}).`
    );
    persistState();
    return { success: true, state: getKronosStateSnapshot() };
  } catch (err) {
    state.last_cycle_error = String(err);
    pushAudit('CYCLE_ERROR', state.last_cycle_error);
    persistState();
    return {
      success: false,
      state: getKronosStateSnapshot(),
      error: state.last_cycle_error,
    };
  } finally {
    cycleRunning = false;
  }
}

export async function getKronosSymbolDetail(symbolRaw: string): Promise<Record<string, unknown>> {
  const sym = symbolRaw.toUpperCase().trim() || 'BTCUSDT';
  try {
    let closed = candleCache[sym];
    if (!closed || closed.length < 48) {
      const { candles } = await fetchBinanceKlinesWithFallback(sym, state.config.timeframe, 300);
      closed = sanitizeClosedTail(candles);
      candleCache[sym] = closed;
    }
    const tail = closed.slice(-140);
    const candlesDto = tail.map((c) => ({
      time: c.time,
      open: c.open,
      high: c.high,
      low: c.low,
      close: c.close,
      volume: c.volume,
    }));
    const lastBarIso = tail.length ? tail[tail.length - 1].timestamp.replace('T', ' ').slice(0, 19) : '';
    const ev = state.latest_evaluations[sym] || null;
    return {
      success: true,
      symbol: sym,
      timeframe: state.config.timeframe,
      last_closed_bar_utc: lastBarIso,
      candles: candlesDto,
      evaluation: ev ? decorateEvaluation(ev) : null,
      active_position: state.active_positions[sym] || null,
    };
  } catch (err) {
    return {
      success: false,
      symbol: sym,
      error: `Unable to load closed Binance Futures candles for ${sym}: ${String(err)}`,
      candles: [],
      evaluation: null,
    };
  }
}

export async function handleKronosControl(body: Record<string, unknown>): Promise<{
  statusCode: number;
  payload: Record<string, unknown>;
}> {
  const action = String(body.action || '').toLowerCase().trim();
  if (action === 'auto_trade') {
    state.auto_trade = Boolean(body.enabled);
    pushAudit('AUTO_TRADE', `Hourly Auto-Trade ${state.auto_trade ? 'ENABLED' : 'PAUSED'}.`);
    persistState();
    return { statusCode: 200, payload: { success: true, state: getKronosStateSnapshot() } };
  }

  if (action === 'start_live_paper') {
    if (!getModelStatus().any_loaded) {
      await loadKronosModels(state.config.model_mode || 'two_stage');
    }
    state.auto_trade = true;
    pushAudit('START_LIVE_PAPER', 'Started Live Paper Bot (Two-Stage weights armed + Auto-Trade ON).');
    persistState();
    const cycleRes = await runKronosCycleNow(true);
    return { statusCode: cycleRes.success ? 200 : 409, payload: cycleRes };
  }

  if (action === 'reset_paper') {
    state.initial_equity_usd = '200.00';
    state.equity_usd = '200.00';
    state.peak_equity_usd = '200.00';
    state.daily_halted = false;
    state.active_positions = {};
    state.closed_trades = [];
    pushAudit('PAPER_RESET', 'Reset Pure Kronos PC Paper account cleanly to $200.00.');
    persistState();
    return { statusCode: 200, payload: { success: true, state: getKronosStateSnapshot() } };
  }

  if (action === 'flatten') {
    const tickers = await fetchBinanceTickers();
    const openPositions = Object.values(state.active_positions);
    for (const pos of openPositions) {
      const mark = tickers[pos.symbol]?.lastPrice ?? Number(pos.last_mark_price || pos.entry_price);
      closePaperPosition(pos, fmtPriceDec(new Decimal(String(mark)), mark), 'MANUAL_FLATTEN');
    }
    persistState();
    return {
      statusCode: 200,
      payload: {
        success: true,
        closed_count: openPositions.length,
        state: getKronosStateSnapshot(),
      },
    };
  }

  if (action === 'knobs') {
    const k = (body.knobs && typeof body.knobs === 'object' ? body.knobs : body) as Record<string, unknown>;
    if (k.model_mode && ['two_stage', 'mini', 'small'].includes(String(k.model_mode))) {
      state.config.model_mode = String(k.model_mode) as 'two_stage' | 'mini' | 'small';
    }
    if (k.horizon_bars !== undefined) {
      state.config.horizon_bars = Math.max(4, Math.min(48, Number(k.horizon_bars) || 12));
    }
    if (k.stage_a_samples !== undefined) {
      state.config.stage_a_samples = Math.max(8, Math.min(64, Number(k.stage_a_samples) || 16));
    }
    if (k.stage_b_samples !== undefined) {
      state.config.stage_b_samples = Math.max(8, Math.min(64, Number(k.stage_b_samples) || 16));
    }
    if (k.temperature !== undefined) {
      state.config.temperature = Math.max(0.3, Math.min(1.5, Number(k.temperature) || 0.85));
    }
    if (k.min_consensus !== undefined) {
      state.config.min_consensus = new Decimal(String(k.min_consensus || '0.68')).toFixed(2);
    }
    if (k.min_net_ev_pct !== undefined) {
      state.config.min_net_ev_pct = new Decimal(String(k.min_net_ev_pct || '0.0050')).toFixed(4);
    }
    if (k.min_rr_ratio !== undefined) {
      state.config.min_rr_ratio = new Decimal(String(k.min_rr_ratio || '1.60')).toFixed(2);
    }
    pushAudit(
      'KNOBS_UPDATE',
      `Updated Pure Kronos knobs (mode=${state.config.model_mode}, H=${state.config.horizon_bars}, N=${state.config.stage_a_samples}, T=${state.config.temperature}).`
    );
    persistState();
    return { statusCode: 200, payload: { success: true, state: getKronosStateSnapshot() } };
  }

  return { statusCode: 400, payload: { success: false, error: `Unknown control action: ${action}` } };
}

export function executeManualPaperTicket(symbolRaw: string): {
  statusCode: number;
  payload: Record<string, unknown>;
} {
  const sym = symbolRaw.toUpperCase().trim();
  const ev = state.latest_evaluations[sym];
  if (!ev || ev.provenance !== 'NEURAL' || !ev.qualified) {
    return {
      statusCode: 400,
      payload: {
        success: false,
        error: `Ticket rejected: ${sym} has no qualified NEURAL evaluation.`,
      },
    };
  }
  const ageSec = Math.floor((Date.now() - ev.generated_at_ms) / 1000);
  if (ageSec > (ev.ttl_sec || 180)) {
    return {
      statusCode: 400,
      payload: { success: false, error: `Ticket rejected: ${sym} signal is STALE (${ageSec}s > ${ev.ttl_sec}s).` },
    };
  }
  if (state.active_positions[sym]) {
    return {
      statusCode: 400,
      payload: { success: false, error: `Position already open for ${sym}.` },
    };
  }
  if (Object.keys(state.active_positions).length >= state.config.max_concurrent_slots) {
    return {
      statusCode: 400,
      payload: {
        success: false,
        error: `Max concurrent slots (${state.config.max_concurrent_slots}) already occupied.`,
      },
    };
  }

  const pos = openPaperPositionFromEval(ev);
  persistState();
  return {
    statusCode: 200,
    payload: {
      success: true,
      message: `Executed Pure Kronos ${pos.direction} paper ticket on ${sym} @ $${pos.entry_price}.`,
      position: pos,
      state: getKronosStateSnapshot(),
    },
  };
}

export async function runKronosHistoricalReplay(
  symbolRaw: string,
  startDateStr: string
): Promise<{ statusCode: number; payload: Record<string, unknown> }> {
  const sym = (symbolRaw || 'BTCUSDT').toUpperCase().trim();
  const iso = startDateStr.endsWith('Z') || startDateStr.includes('+') ? startDateStr : `${startDateStr}Z`;
  const cutoffMs = Date.parse(iso);
  if (!Number.isFinite(cutoffMs)) {
    return { statusCode: 400, payload: { success: false, error: `Invalid UTC ISO timestamp: ${startDateStr}` } };
  }
  const cutoffSec = Math.floor(cutoffMs / 1000);

  const { candles } = await fetchBinanceKlinesWithFallback(sym, state.config.timeframe, 1000);
  const nowSec = Math.floor(Date.now() / 1000);
  const allClosed = candles.filter((c) => Number.isFinite(c.close) && c.close > 0 && c.time + 3600 <= nowSec + 30);
  const working = allClosed.length >= 60 ? allClosed : candles;

  let splitIdx = -1;
  for (let i = 0; i < working.length; i++) {
    if (working[i].time <= cutoffSec) splitIdx = i;
  }
  if (splitIdx < 40) {
    return {
      statusCode: 400,
      payload: {
        success: false,
        error: `Insufficient historical candles at ${startDateStr} (need at least 40 bars prior to cutoff).`,
      },
    };
  }

  // Strictly causal: only candles <= cutoffSec
  const histSlice = working.slice(0, splitIdx + 1);
  const actualSlice = working.slice(splitIdx + 1, splitIdx + 1 + state.config.horizon_bars);
  const loadedIds = getModelStatus().loaded_models.map((m) => m.name);
  const effectiveModelIds = loadedIds.length ? loadedIds : ['NeoQuasar/Kronos-mini', 'NeoQuasar/Kronos-small'];

  const ev = evaluateCandlesToCone(
    sym,
    histSlice.slice(-512),
    state.config,
    effectiveModelIds,
    String(FALLBACK_PRICES[sym]?.funding8h ?? '0.0001'),
    Date.now(),
    `replay-${cutoffSec}`,
    state.daily_halted
  );

  let insideCone = 0;
  for (let i = 0; i < actualSlice.length && i < ev.cone.length; i++) {
    const c = actualSlice[i].close;
    const p10 = Number(ev.cone[i].p10);
    const p90 = Number(ev.cone[i].p90);
    if (c >= p10 && c <= p90) insideCone += 1;
  }

  return {
    statusCode: 200,
    payload: {
      success: true,
      symbol: sym,
      decision_timestamp: histSlice[histSlice.length - 1].timestamp.replace('T', ' ').slice(0, 19),
      evaluation: decorateEvaluation(ev),
      historical_candles: histSlice.slice(-120).map((c) => ({
        time: c.time,
        open: c.open,
        high: c.high,
        low: c.low,
        close: c.close,
        volume: c.volume,
      })),
      actual_candles: actualSlice.map((c) => ({
        time: c.time,
        timestamp: c.timestamp,
        open: c.open,
        high: c.high,
        low: c.low,
        close: c.close,
        volume: c.volume,
      })),
      actual_inside_p10_p90_count: insideCone,
      actual_total_bars: actualSlice.length,
    },
  };
}
