import type Decimal from 'decimal.js';
import type { LiveTickerItem } from './dataStore.js';
import type { NeonStrategyConfig } from './neonStrategy.js';
import type { NeonRealityGapPayload } from './neonRealityGap.js';
import type { CandlestickDecisionMode } from './neonCandlestickEngine.js';

export type NeonWinScenarioId =
  | 'REALISTIC_LIVE_FRICTION'
  | 'FAVORABLE_TREND_REALISTIC'
  | 'CHOP_STRESS_REALISTIC'
  | 'IDEAL_ZERO_FRICTION';

export type SimMarketRegime =
  | 'TREND_EXPANSION'
  | 'BALANCED_ROTATION'
  | 'CHOP_WHIPSAW'
  | 'VOL_LIQUIDATION_SHOCK';

export type HonestyGrade =
  | 'STATISTICALLY_VIABLE'
  | 'MARGINAL_FRICTION_BOUND'
  | 'NO_PROVEN_EDGE'
  | 'NEGATIVE_EXPECTANCY_TRAP'
  | 'BACKTEST_ILLUSION_WARNING';

export interface NeonWinSimRequest {
  scenario?: NeonWinScenarioId | string;
  initial_equity_usd?: number;
  horizon_days?: number;
  seed?: number;
  dynamic_compounding?: boolean;
  candlestick_mode?: CandlestickDecisionMode | string;
  config?: NeonStrategyConfig;
  tickers?: Record<string, LiveTickerItem>;
}

export interface NeonSimBotSummary {
  bot_id: 'BOT-05' | 'BOT-06';
  bot_name: 'NEON-5' | 'NEON-6';
  role: string;
  allocated_equity_usd: number;
  final_equity_usd: number;
  net_pnl_usd: number;
  return_pct: number;
  trades: number;
  wins: number;
  losses: number;
  win_rate_pct: number;
  profit_factor: number;
  avg_r_multiple: number;
  max_drawdown_pct: number;
  best_trade_usd: number;
  worst_trade_usd: number;
  fees_paid_usd: number;
  slippage_paid_usd: number;
  funding_paid_usd: number;
  missed_limit_fills: number;
  maker_fill_ratio_pct: number;
  maker_fee_savings_usd: number;
  longest_win_streak: number;
  longest_loss_streak: number;
}

export interface NeonSimTradeRecord {
  trade_id: string;
  day: number;
  timestamp_label: string;
  regime: SimMarketRegime;
  bot_id: 'BOT-05' | 'BOT-06';
  bot_name: 'NEON-5' | 'NEON-6';
  symbol: string;
  side: 'LONG' | 'SHORT';
  entry_type: 'MAKER' | 'TAKER';
  exit_type: 'MAKER' | 'TAKER';
  entry_price: number;
  exit_price: number;
  notional_usd: number;
  r_multiple: number;
  fee_usd: number;
  slippage_usd: number;
  funding_usd: number;
  net_pnl_usd: number;
  equity_after_usd: number;
  exit_reason: string;
  is_win: boolean;
}

export interface NeonSimEquityPoint {
  day: number;
  label: string;
  regime: SimMarketRegime;
  combined_equity_usd: number;
  neon5_equity_usd: number;
  neon6_equity_usd: number;
  p10_equity_usd: number;
  p50_equity_usd: number;
  p90_equity_usd: number;
  combined_return_pct: number;
  drawdown_pct: number;
  cumulative_trades: number;
}

export interface NeonMonteCarloSummary {
  paths: number;
  win_probability_pct: number;
  prob_double_account_pct: number;
  prob_drawdown_gt_15pct: number;
  prob_drawdown_gt_20pct: number;
  prob_loss_gt_10pct: number;
  p05_final_equity_usd: number;
  p10_final_equity_usd: number;
  p50_final_equity_usd: number;
  p90_final_equity_usd: number;
  p05_return_pct: number;
  p10_return_pct: number;
  p50_return_pct: number;
  p90_return_pct: number;
  median_max_dd_pct: number;
  p90_max_dd_pct: number;
}

export interface NeonExecutionFrictionAudit {
  realism_mode: 'NEAR_REALISTIC_BINANCE_FUTURES' | 'THEORETICAL_ZERO_FRICTION';
  gross_pnl_before_friction_usd: number;
  exchange_fees_usd: number;
  slippage_cost_usd: number;
  funding_cost_usd: number;
  adverse_selection_drag_usd: number;
  total_friction_drag_usd: number;
  friction_pct_of_initial: number;
  missed_limit_fills: number;
  chase_taker_conversions: number;
  stop_hunt_wickouts: number;
  fat_tail_sl_events: number;
  api_glitch_events: number;
  maker_fill_ratio_pct: number;
  avg_blended_cost_bps_per_trade: number;
  bleed_guard_throttled_trades: number;
  regime_day_share_pct: {
    trend: number;
    balanced: number;
    chop: number;
    vol_shock: number;
  };
}

export interface AlphaLeakItem {
  label: string;
  cost_usd: number;
  share_of_friction_pct: number;
  detail: string;
}

export interface AntiFalseHopeAudit {
  honesty_grade: HonestyGrade;
  honesty_label: string;
  verdict_explanation: string;
  representative_path_type: 'ENSEMBLE_MEDIAN_P50';
  selected_median_path_index: number;
  breakeven_win_rate_pct: number;
  simulated_net_win_rate_pct: number;
  edge_margin_pp: number;
  t_statistic: number;
  p_value_one_sided: number;
  is_statistically_significant: boolean;
  deflated_sharpe_ratio: number;
  oos_alpha_decay_pct: number;
  live_ledger_blend_weight_pct: number;
  live_ledger_sample_trades: number;
  epistemic_wr_sigma_pp: number;
  friction_erosion_pct: number;
  fee_schedule_label: string;
  top_alpha_leaks: AlphaLeakItem[];
}

export interface NeonWinSimulationPayload {
  simulation_id: string;
  timestamp_utc: string;
  scenario: NeonWinScenarioId;
  scenario_label: string;
  scenario_description: string;
  seed: number;
  horizon_days: number;
  initial_equity_usd: number;
  dynamic_compounding: boolean;
  candlestick_mode: CandlestickDecisionMode;
  candlestick_mode_label: string;
  verdict: 'STRONG_WIN' | 'STEADY_WIN' | 'FLAT_CONTESTED' | 'DRAWDOWN';
  empirical_anchor: {
    historical_bars: number;
    historical_trades: number;
    historical_win_rate_pct: number;
    historical_net_pnl_usd: number;
    historical_alpha_vs_bh_usd: number;
    bootstrapped_win_r_samples: number;
    bootstrapped_loss_r_samples: number;
    live_ledger_trades: number;
    live_ledger_win_rate_pct: number;
    shrunk_base_win_prob_pct: number;
  };
  execution_friction: NeonExecutionFrictionAudit;
  anti_false_hope: AntiFalseHopeAudit;
  reality_gap: NeonRealityGapPayload;
  fleet_summary: {
    final_equity_usd: number;
    net_pnl_usd: number;
    return_pct: number;
    total_trades: number;
    total_wins: number;
    total_losses: number;
    win_rate_pct: number;
    profit_factor: number;
    expectancy_usd: number;
    max_drawdown_pct: number;
    sharpe_annualized: number;
    total_fees_usd: number;
    maker_fee_savings_usd: number;
    longest_win_streak: number;
    longest_loss_streak: number;
    active_regime: string;
  };
  bots: {
    neon5: NeonSimBotSummary;
    neon6: NeonSimBotSummary;
  };
  monte_carlo: NeonMonteCarloSummary;
  equity_series: NeonSimEquityPoint[];
  recent_trades: NeonSimTradeRecord[];
}

export interface MarkovProfile {
  label: string;
  description: string;
  zeroFriction: boolean;
  initialRegime: SimMarketRegime;
  // Transition probabilities from current regime -> [TREND, BALANCED, CHOP, VOL_SHOCK]
  transitions: Record<SimMarketRegime, [number, number, number, number]>;
  neon5WinOffset: number;
  neon6WinOffset: number;
  neon5TradesPerDay: number;
  neon6TradesPerDay: number;
  neon5MakerEntryProb: number;
  neon6MakerEntryProb: number;
  missedWinLimitProb5: number;
  missedWinLimitProb6: number;
  oosAlphaDecayFrac: number; // Fraction of excess win-rate above 50% decayed out-of-sample
  liveLedgerBlendWeight: number; // Weight on real observed Binance trades vs OHLCV backtest
  epistemicSigma: number; // Per-path latent win-rate uncertainty (std dev)
}

export interface RegimeModifiers {
  winDelta: number;
  winRScale: number;
  freqScale: number;
  slSlippageBps: number; // Base taker stop-market slippage in bps
  fatTailJumpBps: number; // Additional cascade jump slippage in bps on tail events
  fatTailProb: number; // Probability of a liquidation/gap cascade on SL
  stopHuntProb: number; // Probability a winning setup gets wicked out at SL first
  entrySpreadBps: number; // Taker entry spread + REST latency drift in bps
  fundingPer8hBps: number; // Typical crowded funding carry per 8h crossing in bps
  dynamicRiskMult: number; // NEON v2.0 volatility/regime adaptation
}

export interface CandlestickModeModifiers {
  label: string;
  roleSummary: string;
  freqMult: number;
  winDelta: number;
  makerEntryBoost: number;
  slSlipScale: number;
  lossRScale: number;
}

export interface EmpiricalRPools {
  baseWinProb: number;
  ohlcvWinRs: number[];
  ohlcvLossRs: number[];
  liveWinRs: number[];
  liveLossRs: number[];
  liveTradesCount: number;
  liveRawWinRatePct: number;
}

export interface BotSimTracker {
  botId: 'BOT-05' | 'BOT-06';
  botName: 'NEON-5' | 'NEON-6';
  role: string;
  initialEquity: Decimal;
  equity: Decimal;
  peakEquity: Decimal;
  maxDdPct: Decimal;
  grossProfit: Decimal;
  grossLoss: Decimal;
  grossBeforeFriction: Decimal;
  feesPaid: Decimal;
  slippagePaid: Decimal;
  fundingPaid: Decimal;
  adverseSelectionDrag: Decimal;
  takerFeesAlt: Decimal;
  totalNotional: Decimal;
  trades: number;
  wins: number;
  losses: number;
  makerLegs: number;
  totalLegs: number;
  missedLimitFills: number;
  chaseTakerConversions: number;
  stopHuntWickouts: number;
  fatTailSlEvents: number;
  apiGlitchEvents: number;
  throttledTrades: number;
  slFillsCount: number;
  sumR: Decimal;
  bestTrade: Decimal;
  worstTrade: Decimal;
  currentWinStreak: number;
  longestWinStreak: number;
  consecutiveLosses: number;
  longestLossStreak: number;
}

export interface SingleTradeSimInput {
  isBot5: boolean;
  curEq: Decimal;
  initEq: Decimal;
  peakEq: Decimal;
  consecutiveLosses: number;
  regime: SimMarketRegime;
  dayShockNegative: boolean;
  pathWrDrift: number; // Per-path epistemic parameter uncertainty
  profile: MarkovProfile;
  pools: EmpiricalRPools;
  cfg: NeonStrategyConfig;
  dynamicCompounding: boolean;
  candleMods: CandlestickModeModifiers;
  rng: () => number;
}

export interface SingleTradeSimOutput {
  executed: boolean;
  missedWinLimit: boolean;
  chaseTakerConverted: boolean;
  stopHuntWickout: boolean;
  fatTailSlEvent: boolean;
  apiGlitchEvent: boolean;
  throttledByGuard: boolean;
  isWin: boolean;
  entryType: 'MAKER' | 'TAKER';
  exitType: 'MAKER' | 'TAKER';
  notionalD: Decimal;
  rMultipleD: Decimal;
  grossPnlD: Decimal;
  feeUsdD: Decimal;
  takerAltFeeD: Decimal;
  slippageUsdD: Decimal;
  fundingUsdD: Decimal;
  adverseSelectionUsdD: Decimal;
  netPnlD: Decimal;
  exitReason: string;
}
