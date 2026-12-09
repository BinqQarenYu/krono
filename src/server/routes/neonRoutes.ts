import { Request, Response, Router } from 'express';
import Decimal from 'decimal.js';
import { FALLBACK_PRICES, PaperPosition, fetchBinanceTickers } from '../dataStore.js';
import { botRuntime } from '../botRuntimeState.js';
import {
  buildNeonEquityCurve,
  computeLiveForensicAudit,
  evaluateNeonUniverse,
  loadNeonConfig,
  runNeonBacktest,
  saveNeonConfig,
  NEON_CORE_UNIVERSE,
  NEON_QUARANTINED_SYMBOLS,
} from '../neonStrategy.js';
import { computeNeonDynamicState, runNeonAiBleedAssessment } from '../neonDynamicAi.js';
import {
  NeonWinScenarioId,
  computeCandlestickModeBenchmarks,
  runNeonWinSimulation,
} from '../neonWinSimulator.js';
import { normalizeCandlestickMode, scanNeonCandlestickUniverse } from '../neonCandlestickEngine.js';

export function createNeonRouter(): Router {
  const router = Router();

  router.get('/api/neon/overview', async (_req: Request, res: Response) => {
    try {
      const config = loadNeonConfig();
      const tickers = await fetchBinanceTickers();
      const forensicAudit = computeLiveForensicAudit();
      const scanner = await evaluateNeonUniverse(
        tickers,
        botRuntime.paperCurrentEquity,
        config,
        botRuntime.paperOpenPositions.length
      );
      const [btcBearBt, btcBullBt] = await Promise.all([
        runNeonBacktest({ symbol: 'BTCUSDT', initial_equity: 200, mirror_bull: false, config }),
        runNeonBacktest({ symbol: 'BTCUSDT', initial_equity: 200, mirror_bull: true, config }),
      ]);

      res.json({
        success: true,
        strategy: {
          name: config.strategy_name,
          version: config.version,
          core_universe: NEON_CORE_UNIVERSE,
          quarantined_symbols: NEON_QUARANTINED_SYMBOLS,
          config,
        },
        forensic_audit: forensicAudit,
        live_scanner: scanner,
        benchmarks: {
          real_bear_1h: btcBearBt,
          mirrored_bull_1h: btcBullBt,
        },
      });
    } catch (err) {
      res.status(500).json({ success: false, error: String(err) });
    }
  });

  router.post('/api/neon/config', (req: Request, res: Response) => {
    try {
      const updated = saveNeonConfig(req.body || {});
      res.json({
        success: true,
        config: updated,
        message: `NEON Strategy configuration updated (${updated.enabled ? 'ACTIVE' : 'STANDBY'}).`,
      });
    } catch (err) {
      res.status(500).json({ success: false, error: String(err) });
    }
  });

  router.get('/api/neon/equity-curve', async (req: Request, res: Response) => {
    try {
      const scope = String(req.query.scope || 'CORE_BASKET').toUpperCase();
      const initialEquity = Number(req.query.initial_equity ?? 200);
      const mirrorBull = String(req.query.mirror_bull || 'false').toLowerCase() === 'true';
      const config = loadNeonConfig();
      const payload = await buildNeonEquityCurve({
        scope,
        initial_equity: Number.isFinite(initialEquity) && initialEquity >= 10 ? initialEquity : 200,
        mirror_bull: mirrorBull,
        config,
      });
      res.json({ success: true, equity_curve: payload });
    } catch (err) {
      res.status(500).json({ success: false, error: String(err) });
    }
  });

  router.post('/api/neon/backtest', async (req: Request, res: Response) => {
    try {
      const symbol = String(req.body?.symbol || 'BTCUSDT').toUpperCase();
      const initialEquity = Number(req.body?.initial_equity ?? 200);
      const mirrorBull = Boolean(req.body?.mirror_bull ?? false);
      const config = loadNeonConfig();
      const result = await runNeonBacktest({
        symbol,
        initial_equity: Number.isFinite(initialEquity) && initialEquity > 10 ? initialEquity : 200,
        mirror_bull: mirrorBull,
        config,
      });
      res.json({ success: true, backtest: result });
    } catch (err) {
      res.status(500).json({ success: false, error: String(err) });
    }
  });

  router.post('/api/neon/execute', async (req: Request, res: Response) => {
    try {
      const symbol = String(req.body?.symbol || 'BTCUSDT').toUpperCase();
      const sideRaw = String(req.body?.side || 'SELL').toUpperCase();
      const side = sideRaw === 'BUY' || sideRaw === 'LONG' ? 'BUY' : 'SELL';
      const tickers = await fetchBinanceTickers();
      const marketPrice = Number(
        req.body?.entry_price || tickers[symbol]?.lastPrice || FALLBACK_PRICES[symbol]?.price || 88000
      );
      const entryD = new Decimal(String(marketPrice));
      const slD = new Decimal(
        String(req.body?.stop_loss || (side === 'BUY' ? marketPrice * 0.9915 : marketPrice * 1.0085))
      );
      const tpD = new Decimal(
        String(req.body?.take_profit || (side === 'BUY' ? marketPrice * 1.017 : marketPrice * 0.983))
      );
      const notionalD = new Decimal(String(req.body?.notional_usd || 60));
      const qtyD = notionalD.div(entryD).toDecimalPlaces(4);

      const pos: PaperPosition = {
        position_id: `NEON-${symbol}-${Date.now()}`,
        symbol,
        side,
        entry_price: Number(entryD.toPrecision(6)),
        stop_loss: Number(slD.toPrecision(6)),
        take_profit: Number(tpD.toPrecision(6)),
        quantity: Number(qtyD.toString()),
        state: 'NEON_BRACKETS_ACTIVE',
        entry_time: new Date().toISOString(),
        duration_minutes: 0,
        duration_hours: 0,
      };
      botRuntime.paperOpenPositions.unshift(pos);

      res.json({
        success: true,
        message: `NEON Ticket Dispatched: ${side} ${pos.quantity} ${symbol} @ $${pos.entry_price} (SL: $${pos.stop_loss} | TP: $${pos.take_profit})`,
        position: pos,
      });
    } catch (err) {
      res.status(500).json({ success: false, error: String(err) });
    }
  });

  // NEON v2.0 Dynamic Adaptive Quant State & AI-Assisted Bleed Auditor
  router.get('/api/neon/dynamic-state', async (req: Request, res: Response) => {
    try {
      const simulateBleed = String(req.query.simulate_bleed || 'false').toLowerCase() === 'true';
      const simulateWin = String(req.query.simulate_win || 'false').toLowerCase() === 'true';
      const config = loadNeonConfig();
      const tickers = await fetchBinanceTickers();
      const dynamicState = await computeNeonDynamicState({
        tickers,
        equityUsd: botRuntime.paperCurrentEquity,
        openPositionCount: botRuntime.paperOpenPositions.length,
        config,
        simulateBleed,
        simulateWin,
      });
      res.json({ success: true, dynamic_state: dynamicState });
    } catch (err) {
      res.status(500).json({ success: false, error: String(err) });
    }
  });

  router.post('/api/neon/dynamic-mode', async (req: Request, res: Response) => {
    try {
      const patch: Record<string, boolean> = {};
      if (typeof req.body?.dynamic_adaptation_enabled === 'boolean') {
        patch.dynamic_adaptation_enabled = req.body.dynamic_adaptation_enabled;
      }
      if (typeof req.body?.auto_bleed_guard_enabled === 'boolean') {
        patch.auto_bleed_guard_enabled = req.body.auto_bleed_guard_enabled;
      }
      const updated = saveNeonConfig(patch);
      const tickers = await fetchBinanceTickers();
      const dynamicState = await computeNeonDynamicState({
        tickers,
        equityUsd: botRuntime.paperCurrentEquity,
        openPositionCount: botRuntime.paperOpenPositions.length,
        config: updated,
        simulateBleed: Boolean(req.body?.simulate_bleed),
        simulateWin: Boolean(req.body?.simulate_win),
      });
      res.json({
        success: true,
        config: updated,
        dynamic_state: dynamicState,
        message: `NEON Dynamic Controls updated (Auto-Adapt: ${updated.dynamic_adaptation_enabled ? 'ON' : 'OFF'} · Bleed Guard: ${updated.auto_bleed_guard_enabled ? 'ON' : 'OFF'}).`,
      });
    } catch (err) {
      res.status(500).json({ success: false, error: String(err) });
    }
  });

  router.post('/api/neon/ai-bleed-audit', async (req: Request, res: Response) => {
    try {
      const simulateBleed = Boolean(req.body?.simulate_bleed ?? false);
      const simulateWin = Boolean(req.body?.simulate_win ?? false);
      const focusNote = typeof req.body?.focus_note === 'string' ? req.body.focus_note : undefined;
      const config = loadNeonConfig();
      const tickers = await fetchBinanceTickers();
      const dynamicState = await computeNeonDynamicState({
        tickers,
        equityUsd: botRuntime.paperCurrentEquity,
        openPositionCount: botRuntime.paperOpenPositions.length,
        config,
        simulateBleed,
        simulateWin,
      });
      const assessment = await runNeonAiBleedAssessment({
        dynamicState,
        config,
        focusNote,
      });
      res.json({
        success: true,
        assessment,
        dynamic_state: {
          ...dynamicState,
          latest_ai_assessment: assessment,
        },
      });
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      const status = message.includes('GEMINI_API_KEY') ? 503 : 500;
      res.status(status).json({ success: false, error: message });
    }
  });

  router.post('/api/neon/ai-apply-patch', async (req: Request, res: Response) => {
    try {
      const patch = req.body?.patch;
      if (!patch || typeof patch !== 'object') {
        res.status(400).json({ success: false, error: 'Missing AI remediation patch payload.' });
        return;
      }
      const updated = saveNeonConfig({
        risk_per_trade_pct: patch.risk_per_trade_pct,
        min_adx_14: patch.min_adx_14,
        tp_r_multiple: patch.tp_r_multiple,
        sl_atr_multiplier: patch.sl_atr_multiplier,
        sl_cooldown_minutes: patch.sl_cooldown_minutes,
        max_concurrent_positions: patch.max_concurrent_positions,
        session_gate_enabled: patch.session_gate_enabled,
        enabled: patch.enabled,
      });
      const tickers = await fetchBinanceTickers();
      const dynamicState = await computeNeonDynamicState({
        tickers,
        equityUsd: botRuntime.paperCurrentEquity,
        openPositionCount: botRuntime.paperOpenPositions.length,
        config: updated,
        simulateBleed: Boolean(req.body?.simulate_bleed),
        simulateWin: Boolean(req.body?.simulate_win),
      });
      res.json({
        success: true,
        config: updated,
        dynamic_state: dynamicState,
        message: `Applied AI Remediation Patch: Risk ${updated.risk_per_trade_pct}% · ADX >= ${updated.min_adx_14} · SL ${updated.sl_atr_multiplier}x ATR · TP ${updated.tp_r_multiple}R · Cooldown ${updated.sl_cooldown_minutes}m.`,
      });
    } catch (err) {
      res.status(500).json({ success: false, error: String(err) });
    }
  });

  // NEON Win Simulator & Reality Gap
  router.get('/api/neon/win-simulation', async (req: Request, res: Response) => {
    try {
      const scenario = String(req.query.scenario || 'REALISTIC_LIVE_FRICTION').toUpperCase() as NeonWinScenarioId;
      const initialEquity = Number(req.query.initial_equity ?? 1000);
      const horizonDays = Number(req.query.horizon_days ?? 90);
      const seed = req.query.seed ? Number(req.query.seed) : undefined;
      const dynamicCompounding = String(req.query.dynamic_compounding ?? 'true').toLowerCase() !== 'false';
      const candlestickMode = normalizeCandlestickMode(String(req.query.candlestick_mode || 'OFF'));
      const [config, tickers] = [loadNeonConfig(), await fetchBinanceTickers()];

      const simulation = await runNeonWinSimulation({
        scenario,
        initial_equity_usd: initialEquity,
        horizon_days: horizonDays,
        seed,
        dynamic_compounding: dynamicCompounding,
        candlestick_mode: candlestickMode,
        config,
        tickers,
      });
      res.json({ success: true, simulation });
    } catch (err) {
      res.status(500).json({ success: false, error: String(err) });
    }
  });

  router.post('/api/neon/win-simulation', async (req: Request, res: Response) => {
    try {
      const scenario = String(req.body?.scenario || 'REALISTIC_LIVE_FRICTION').toUpperCase() as NeonWinScenarioId;
      const initialEquity = Number(req.body?.initial_equity ?? 1000);
      const horizonDays = Number(req.body?.horizon_days ?? 90);
      const seed = req.body?.seed ? Number(req.body.seed) : undefined;
      const dynamicCompounding = req.body?.dynamic_compounding !== false;
      const candlestickMode = normalizeCandlestickMode(String(req.body?.candlestick_mode || 'OFF'));
      const [config, tickers] = [loadNeonConfig(), await fetchBinanceTickers()];

      const simulation = await runNeonWinSimulation({
        scenario,
        initial_equity_usd: initialEquity,
        horizon_days: horizonDays,
        seed,
        dynamic_compounding: dynamicCompounding,
        candlestick_mode: candlestickMode,
        config,
        tickers,
      });
      res.json({ success: true, simulation });
    } catch (err) {
      res.status(500).json({ success: false, error: String(err) });
    }
  });

  router.get('/api/neon/reality-gap', async (req: Request, res: Response) => {
    try {
      const scenario = String(req.query.scenario || 'REALISTIC_LIVE_FRICTION').toUpperCase() as NeonWinScenarioId;
      const initialEquity = Number(req.query.initial_equity ?? 1000);
      const horizonDays = Number(req.query.horizon_days ?? 90);
      const seed = req.query.seed ? Number(req.query.seed) : undefined;
      const dynamicCompounding = String(req.query.dynamic_compounding ?? 'true').toLowerCase() !== 'false';
      const candlestickMode = normalizeCandlestickMode(String(req.query.candlestick_mode || 'OFF'));
      const [config, tickers] = [loadNeonConfig(), await fetchBinanceTickers()];

      const simulation = await runNeonWinSimulation({
        scenario,
        initial_equity_usd: initialEquity,
        horizon_days: horizonDays,
        seed,
        dynamic_compounding: dynamicCompounding,
        candlestick_mode: candlestickMode,
        config,
        tickers,
      });
      res.json({
        success: true,
        reality_gap: simulation.reality_gap,
        scenario: simulation.scenario,
        candlestick_mode: simulation.candlestick_mode,
        horizon_days: simulation.horizon_days,
      });
    } catch (err) {
      res.status(500).json({ success: false, error: String(err) });
    }
  });

  router.get('/api/neon/candlesticks', async (req: Request, res: Response) => {
    try {
      const symbol = String(req.query.symbol || 'BTCUSDT').toUpperCase();
      const interval = String(req.query.interval || '1h').toLowerCase();
      const mode = normalizeCandlestickMode(String(req.query.mode || 'VETO_CONFIRM'));
      const scenario = String(req.query.scenario || 'REALISTIC_LIVE_FRICTION').toUpperCase() as NeonWinScenarioId;
      const initialEquity = Number(req.query.initial_equity ?? 1000);
      const horizonDays = Number(req.query.horizon_days ?? 90);
      const seed = req.query.seed ? Number(req.query.seed) : 20261121;
      const includeBenchmarks = String(req.query.include_benchmarks ?? 'true').toLowerCase() !== 'false';

      const [scan, config, tickers] = await Promise.all([
        scanNeonCandlestickUniverse({ symbol, interval, active_mode: mode }),
        Promise.resolve(loadNeonConfig()),
        fetchBinanceTickers(),
      ]);

      if (includeBenchmarks) {
        scan.mode_benchmarks = await computeCandlestickModeBenchmarks({
          scenario,
          initial_equity_usd: initialEquity,
          horizon_days: horizonDays,
          seed,
          config,
          tickers,
        });
      }

      res.json({ success: true, candlesticks: scan });
    } catch (err) {
      res.status(500).json({ success: false, error: String(err) });
    }
  });

  return router;
}
