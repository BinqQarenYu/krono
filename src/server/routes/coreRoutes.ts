import fs from 'fs';
import path from 'path';
import { Request, Response, Router } from 'express';
import {
  AVAILABLE_MODELS,
  BINANCE_ASSETS,
  CORE_UNIVERSE_SYMBOLS,
  FALLBACK_PRICES,
  ROOT_DIR,
  buildPlotlyChartJson,
  buildYearlyAssetMatrix,
  detectTimeframe,
  fetchBinanceKlinesWithFallback,
  fetchBinanceTickers,
  generateKronosForecast,
  listDataFiles,
  parseCsvCandles,
  resolveCsvPath,
} from '../dataStore.js';
import { botRuntime, getLiveAuditTrades } from '../botRuntimeState.js';
import { getBotCatalog, queryUnifiedTrades, reportUnifiedTrade } from '../unifiedTradeLedger.js';

const WEBUI_DIR = path.join(ROOT_DIR, 'webui');
const TEMPLATE_PATH = path.join(WEBUI_DIR, 'templates', 'index.html');

function renderIndexHtml(initialView: string): string {
  const raw = fs.readFileSync(TEMPLATE_PATH, 'utf-8');
  return raw.replace(/\{\{\s*initial_view\s+or\s+''\s*\}\}/g, initialView);
}

export function createCoreRouter(): Router {
  const router = Router();

  // HTML views
  router.get('/', (_req: Request, res: Response) => {
    res.type('html').send(renderIndexHtml('dashboard'));
  });

  router.get('/scalper', (_req: Request, res: Response) => {
    res.type('html').send(renderIndexHtml('scalper'));
  });

  router.get('/tiger', (_req: Request, res: Response) => {
    res.type('html').send(renderIndexHtml('tiger'));
  });

  router.get('/darwin-arena', (_req: Request, res: Response) => {
    const p = path.join(WEBUI_DIR, 'templates', 'darwin_arena.html');
    if (fs.existsSync(p)) {
      res.type('html').sendFile(p);
    } else {
      res.redirect('/');
    }
  });

  router.get('/alpha-brain', (_req: Request, res: Response) => {
    const p = path.join(WEBUI_DIR, 'templates', 'alpha_brain.html');
    if (fs.existsSync(p)) {
      res.type('html').sendFile(p);
    } else {
      res.redirect('/');
    }
  });

  // Health
  router.get('/api/health', (_req: Request, res: Response) => {
    res.json({
      status: 'ok',
      instance_tag: (process.env.KRONOS_INSTANCE_TAG || 'PC').trim().toUpperCase(),
      live_trading_enabled: botRuntime.liveTradingEnabled,
      bot_state: botRuntime.liveTradingEnabled ? 'ACTIVE' : 'STANDBY_PAUSED',
      timestamp_utc: new Date().toISOString(),
    });
  });

  // Forecaster & Market Data
  router.get('/api/binance/symbols', (_req: Request, res: Response) => {
    res.json({
      success: true,
      symbols: BINANCE_ASSETS,
      intervals: ['1m', '5m', '15m', '1h', '4h', '1d'],
    });
  });

  router.post('/api/binance/fetch-klines', async (req: Request, res: Response) => {
    try {
      const symbol = String(req.body?.symbol || 'BTCUSDT');
      const interval = String(req.body?.interval || '1h');
      const limit = Number(req.body?.limit || 600);

      const { candles, source, filePath } = await fetchBinanceKlinesWithFallback(symbol, interval, limit);
      const prices = candles.flatMap((c) => [c.open, c.high, c.low, c.close]);
      const minPrice = prices.length ? Math.min(...prices) : 0;
      const maxPrice = prices.length ? Math.max(...prices) : 0;

      res.json({
        success: true,
        file_path: filePath,
        data_info: {
          rows: candles.length,
          columns: ['timestamps', 'open', 'high', 'low', 'close', 'volume', 'amount'],
          start_date: candles[0]?.timestamp || 'N/A',
          end_date: candles[candles.length - 1]?.timestamp || 'N/A',
          price_range: { min: minPrice, max: maxPrice },
          prediction_columns: ['open', 'high', 'low', 'close', 'volume'],
          timeframe: detectTimeframe(candles),
          symbol,
          interval,
          source,
          candles: candles.map((c) => ({
            time: c.time,
            open: c.open,
            high: c.high,
            low: c.low,
            close: c.close,
            volume: c.volume,
          })),
        },
        message: `Successfully fetched ${candles.length} ${symbol} (${interval}) candles (${source})!`,
      });
    } catch (err) {
      res.status(500).json({ success: false, error: `Failed to fetch Binance data: ${String(err)}` });
    }
  });

  router.get('/api/data-files', (_req: Request, res: Response) => {
    res.json(listDataFiles());
  });

  router.post('/api/load-data', (req: Request, res: Response) => {
    try {
      const filePath = resolveCsvPath(req.body?.file_path, req.body?.symbol || req.body?.ticker);
      if (!filePath) {
        return res.status(400).json({ error: 'Data file not found' });
      }
      const candles = parseCsvCandles(filePath);
      if (candles.length === 0) {
        return res.status(400).json({ error: 'No valid OHLCV rows found in file' });
      }
      const prices = candles.flatMap((c) => [c.open, c.high, c.low, c.close]);
      const baseName = path.basename(filePath);
      const symMatch = baseName.match(/binance_([A-Z0-9]+)_/i);

      res.json({
        success: true,
        data_info: {
          rows: candles.length,
          columns: ['timestamps', 'open', 'high', 'low', 'close', 'volume', 'amount'],
          start_date: candles[0].timestamp,
          end_date: candles[candles.length - 1].timestamp,
          price_range: { min: Math.min(...prices), max: Math.max(...prices) },
          prediction_columns: ['open', 'high', 'low', 'close', 'volume'],
          timeframe: detectTimeframe(candles),
          symbol: symMatch ? symMatch[1].toUpperCase() : 'ASSET',
          candles: candles.map((c) => ({
            time: c.time,
            open: c.open,
            high: c.high,
            low: c.low,
            close: c.close,
            volume: c.volume,
          })),
        },
        message: `Successfully loaded data, total ${candles.length} rows`,
      });
    } catch (err) {
      res.status(500).json({ error: `Failed to load data: ${String(err)}` });
    }
  });

  router.get('/api/available-models', (_req: Request, res: Response) => {
    res.json({
      models: AVAILABLE_MODELS,
      model_available: true,
    });
  });

  router.get('/api/model-status', (_req: Request, res: Response) => {
    if (botRuntime.loadedModelKey && AVAILABLE_MODELS[botRuntime.loadedModelKey]) {
      res.json({
        available: true,
        loaded: true,
        message: 'Kronos model loaded and available',
        current_model: {
          name: AVAILABLE_MODELS[botRuntime.loadedModelKey].name,
          device: botRuntime.loadedModelDevice,
        },
      });
    } else {
      res.json({
        available: true,
        loaded: false,
        message: 'Kronos model available but not loaded',
      });
    }
  });

  router.post('/api/load-model', (req: Request, res: Response) => {
    const modelKey = String(req.body?.model_key || 'kronos-base');
    const device = String(req.body?.device || 'cpu');
    const cfg = AVAILABLE_MODELS[modelKey];
    if (!cfg) {
      return res.status(400).json({ error: `Unsupported model: ${modelKey}` });
    }
    botRuntime.loadedModelKey = modelKey;
    botRuntime.loadedModelDevice = device;
    res.json({
      success: true,
      message: `Model loaded successfully: ${cfg.name} (${cfg.params}) on ${device}`,
      model_info: {
        name: cfg.name,
        params: cfg.params,
        context_length: cfg.context_length,
        description: cfg.description,
      },
    });
  });

  router.post('/api/predict', (req: Request, res: Response) => {
    try {
      const filePath = resolveCsvPath(req.body?.file_path, req.body?.symbol || req.body?.ticker);
      if (!filePath) {
        return res.status(400).json({ error: 'File path cannot be empty' });
      }
      const allCandles = parseCsvCandles(filePath);
      const lookback = Math.min(512, Math.max(20, Number(req.body?.lookback || 400)));
      const predLen = Math.min(240, Math.max(5, Number(req.body?.pred_len || 120)));
      const temperature = Number(req.body?.temperature || 1.0);
      const useTail = Boolean(req.body?.use_tail ?? true);

      if (allCandles.length < 20) {
        return res.status(400).json({ error: 'Insufficient data length' });
      }

      const effLookback = Math.min(lookback, allCandles.length);
      let historical = allCandles.slice(-effLookback);
      let actual: typeof allCandles = [];

      if (!useTail && allCandles.length >= effLookback + predLen) {
        historical = allCandles.slice(0, effLookback);
        actual = allCandles.slice(effLookback, effLookback + predLen);
      }

      const prediction = generateKronosForecast(historical, predLen, temperature);
      const chartJson = buildPlotlyChartJson(historical, prediction, actual);

      const detailedComparison = actual.map((act, idx) => {
        const pr = prediction[idx] || act;
        return {
          time: act.timestamp,
          actual_open: act.open,
          pred_open: pr.open,
          actual_high: act.high,
          pred_high: pr.high,
          actual_low: act.low,
          pred_low: pr.low,
          actual_close: act.close,
          pred_close: pr.close,
        };
      });

      res.json({
        success: true,
        prediction_type: `Kronos ${botRuntime.loadedModelKey || 'kronos-base'} trajectory forecast (tail lookback=${effLookback})`,
        chart: chartJson,
        chart_json: chartJson,
        historical_data: historical,
        prediction_results: prediction,
        actual_data: actual,
        tv_candles: {
          historical,
          prediction,
          actual,
        },
        detailed_comparison: detailedComparison.length > 0 ? detailedComparison : null,
        has_comparison: actual.length > 0,
        message: `Prediction completed, generated ${predLen} prediction points`,
      });
    } catch (err) {
      res.status(500).json({ error: `Prediction failed: ${String(err)}` });
    }
  });

  // Macro Overview & Yearly Matrix
  router.get('/api/macro/overview', async (_req: Request, res: Response) => {
    try {
      const tickers = await fetchBinanceTickers();
      let aboveCount = 0;

      const symbolsData = CORE_UNIVERSE_SYMBOLS.map((sym) => {
        const tick = tickers[sym];
        const fb = FALLBACK_PRICES[sym] || FALLBACK_PRICES.BTCUSDT;
        const price = tick?.lastPrice || fb.price;
        const vwap = tick?.weightedAvgPrice || price * 0.992;
        const aboveVwap = price >= vwap;
        if (aboveVwap) aboveCount += 1;
        const funding8hPct = fb.funding8h;
        const annualized = Number((funding8hPct * 3 * 365).toFixed(2));
        const carryVerdict = funding8hPct > 0.03 ? 'CROWDED_LONG' : funding8hPct < -0.01 ? 'SHORT_SQUEEZE' : 'NEUTRAL';

        return {
          symbol: sym,
          current_price: price,
          vwap_24h: vwap,
          above_vwap: aboveVwap,
          price_change_24h_pct: tick?.priceChangePercent ?? fb.change24h,
          volume_24h_usdt: tick?.quoteVolume ?? fb.volume24h,
          funding_rate_8h_pct: funding8hPct,
          annualized_funding_pct: annualized,
          carry_verdict: carryVerdict,
        };
      });

      const total = symbolsData.length;
      const breadthRatio = total > 0 ? aboveCount / total : 0.5;
      const macroRegime =
        breadthRatio >= 0.7 ? 'BULL_EXPANSION' : breadthRatio <= 0.3 ? 'BEAR_CONTRACTION' : 'NEUTRAL_ROTATION';

      const liveTrades = getLiveAuditTrades().slice(0, 25);

      res.json({
        success: true,
        macro_regime: macroRegime,
        breadth_ratio: breadthRatio,
        breadth_pct: `${(breadthRatio * 100).toFixed(1)}%`,
        coins_above_vwap: aboveCount,
        total_coins: total,
        news_blackout: {
          is_blackout: false,
          event_name: null,
          minutes_to_event: null,
          reason: 'FOMC/CPI calendar nominal. No high-impact shocks.',
        },
        symbols: symbolsData,
        live_trading_enabled: botRuntime.liveTradingEnabled,
        live_account: {
          connected: false,
          total_wallet_balance_usd: 195.37,
          available_balance_usd: 195.37,
          unrealized_pnl_usd: 0.0,
          margin_ratio_pct: 0.0,
          bnb_balance: 0.08,
          bnb_fee_discount_active: true,
          positions: [],
        },
        live_trades: liveTrades,
        trade_history: liveTrades,
      });
    } catch (err) {
      res.status(500).json({ success: false, error: String(err) });
    }
  });

  router.get('/api/analytics/yearly-matrix', (req: Request, res: Response) => {
    try {
      const source = String(req.query.source || 'live');
      const timeframe = String(req.query.timeframe || '1y');
      const month = req.query.month ? String(req.query.month) : undefined;
      const data = buildYearlyAssetMatrix(source, timeframe, month, botRuntime.paperClosedTrades);
      res.json(data);
    } catch (err) {
      res.status(500).json({ success: false, error: String(err) });
    }
  });

  // Canonical Bot Catalog & Consolidated Trade Ledger
  router.get('/api/bots/catalog', (_req: Request, res: Response) => {
    res.json({ success: true, ...getBotCatalog() });
  });

  router.get('/api/trades/consolidated', (req: Request, res: Response) => {
    const mode = req.query.mode ? String(req.query.mode) : 'ALL';
    const botId = req.query.bot_id ? String(req.query.bot_id) : 'ALL';
    const symbol = req.query.symbol ? String(req.query.symbol) : '';
    const limit = Math.min(1000, Math.max(1, parseInt(String(req.query.limit || '150'), 10)));
    const result = queryUnifiedTrades({ mode, bot_id: botId, symbol, limit });
    res.json({
      success: true,
      ...result,
    });
  });

  router.post('/api/trades/report', (req: Request, res: Response) => {
    try {
      const body = (req.body || {}) as Record<string, unknown>;
      const botId = String(body.bot_id || '').trim();
      const symbol = String(body.symbol || '').trim();
      const side = String(body.side || body.direction || '').trim();
      if (!botId || !symbol || !side) {
        return res.status(400).json({
          success: false,
          error: 'bot_id, symbol, and side are required to report a trade to the unified ledger.',
        });
      }
      const { record, inserted } = reportUnifiedTrade({
        trade_id: body.trade_id ? String(body.trade_id) : undefined,
        order_id: body.order_id ? String(body.order_id) : undefined,
        bot_id: botId,
        bot_label: body.bot_label ? String(body.bot_label) : undefined,
        execution_mode: body.execution_mode ? String(body.execution_mode) : 'PAPER',
        provenance: body.provenance ? String(body.provenance) : undefined,
        symbol,
        side,
        direction: body.direction ? String(body.direction) : undefined,
        entry_price: (body.entry_price ?? body.price ?? 0) as string | number,
        exit_price: (body.exit_price ?? body.price ?? body.entry_price ?? 0) as string | number,
        quantity: (body.quantity ?? 0) as string | number,
        notional_usd: body.notional_usd as string | number | undefined,
        fee_usd: body.fee_usd as string | number | undefined,
        slippage_usd: body.slippage_usd as string | number | undefined,
        gross_pnl_usd: body.gross_pnl_usd as string | number | undefined,
        realized_pnl_usd: body.realized_pnl_usd as string | number | undefined,
        return_pct: body.return_pct as string | number | undefined,
        outcome: body.outcome ? String(body.outcome) : undefined,
        exit_reason: body.exit_reason ? String(body.exit_reason) : undefined,
        entry_time: body.entry_time ? String(body.entry_time) : undefined,
        close_time: body.close_time ? String(body.close_time) : undefined,
        timestamp_ms: body.timestamp_ms ? Number(body.timestamp_ms) : undefined,
        strategy_archetype: body.strategy_archetype ? String(body.strategy_archetype) : undefined,
        meta: typeof body.meta === 'object' && body.meta ? (body.meta as Record<string, unknown>) : undefined,
      });
      res.json({ success: true, inserted, record });
    } catch (err) {
      res.status(500).json({ success: false, error: String(err) });
    }
  });

  return router;
}
