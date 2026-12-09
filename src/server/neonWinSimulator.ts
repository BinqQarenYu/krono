import Decimal from 'decimal.js';
import { FALLBACK_PRICES } from './dataStore.js';
import {
  NEON_CORE_UNIVERSE,
  buildNeonEquityCurve,
  loadNeonConfig,
} from './neonStrategy.js';
import { computeNeonRealityGap } from './neonRealityGap.js';
import {
  CandlestickDecisionMode,
  CandlestickModeBenchmark,
  normalizeCandlestickMode,
} from './neonCandlestickEngine.js';
import type {
  AlphaLeakItem,
  BotSimTracker,
  HonestyGrade,
  NeonSimEquityPoint,
  NeonSimTradeRecord,
  NeonWinSimRequest,
  NeonWinSimulationPayload,
  SimMarketRegime,
} from './neonWinSimTypes.js';
import {
  createBotTracker,
  createRng,
  extractEmpiricalRPools,
  finalizeBotSummary,
  getCandlestickModeModifiers,
  getMarkovProfile,
  getRegimeModifiers,
  nextMarkovRegime,
  normalCdf,
  normalizeScenarioId,
  percentileSorted,
  sampleStandardNormal,
  simulateSingleRealisticTrade,
} from './neonWinSimEngine.js';

export * from './neonWinSimTypes.js';

// ============================================================================
// NEON BOT ANTI-FALSE-HOPE REALISTIC EXECUTION SIMULATOR (Exact Decimal Math)
//
// Calibrated against real Binance USDT-M Futures microstructure & the user's
// observed 293-trade live ledger (data/live_audit_summary.json) to eliminate
// backtest optimism bias and "false hope" projections.
// ============================================================================

export async function runNeonWinSimulation(
  req: NeonWinSimRequest = {}
): Promise<NeonWinSimulationPayload> {
  const cfg = req.config || loadNeonConfig();
  const scenario = normalizeScenarioId(req.scenario);
  const profile = getMarkovProfile(scenario);
  const candlestickMode = normalizeCandlestickMode(req.candlestick_mode);
  const candleMods = getCandlestickModeModifiers(candlestickMode);

  const initialEquityNum =
    Number.isFinite(req.initial_equity_usd) && Number(req.initial_equity_usd) >= 50
      ? Math.min(1000000, Number(req.initial_equity_usd))
      : 1000;
  const horizonDays =
    Number.isFinite(req.horizon_days) && Number(req.horizon_days) >= 7
      ? Math.min(365, Math.round(Number(req.horizon_days)))
      : 90;
  const dynamicCompounding = req.dynamic_compounding !== false;
  const seed =
    Number.isFinite(req.seed) && Number(req.seed) > 0
      ? Math.floor(Number(req.seed))
      : 20261121;

  // 1. Anchor to REAL Core Tier-1 1h OHLCV replays (<=512 bars) + Real Live Binance Ledger
  const empiricalCurve = await buildNeonEquityCurve({
    scope: 'CORE_BASKET',
    initial_equity: 200,
    mirror_bull: false,
    config: cfg,
  });

  const perAssetRiskUsd = (200 / NEON_CORE_UNIVERSE.length) * (cfg.risk_per_trade_pct / 100);
  const empiricalPools = extractEmpiricalRPools(
    empiricalCurve.trade_markers,
    perAssetRiskUsd,
    cfg.tp_r_multiple,
    profile
  );

  const initialEquityD = new Decimal(String(initialEquityNum));
  const halfEqD = initialEquityD.div(2);

  // 2. 250-Path Monte Carlo Ensemble with Epistemic Drift & Persistent Volatility Shock Clusters
  const mcPaths = 250;
  const mcDayMatrix: number[][] = Array.from({ length: horizonDays + 1 }, () => []);
  const mcPathMeta: Array<{
    pathIdx: number;
    pathSeed: number;
    pathWrDrift: number;
    finalEquity: number;
    maxDdPct: number;
  }> = [];

  let mcWinCount = 0;
  let mcDoubleCount = 0;
  let mcDeepDd15Count = 0;
  let mcDeepDd20Count = 0;
  let mcLossGt10Count = 0;

  for (let p = 0; p < mcPaths; p++) {
    if (p > 0 && p % 15 === 0) {
      await new Promise<void>((resolve) => setImmediate(resolve));
    }
    const pathSeed = seed + (p + 1) * 7919;
    const pRng = createRng(pathSeed);
    // Epistemic parameter uncertainty: true future win-rate is unknown (drawn once per world path)
    const pathWrDrift =
      profile.epistemicSigma > 0
        ? Math.max(-0.055, Math.min(0.055, sampleStandardNormal(pRng) * profile.epistemicSigma))
        : 0;

    let eq5 = halfEqD;
    let eq6 = halfEqD;
    let peak5 = halfEqD;
    let peak6 = halfEqD;
    let peakComb = initialEquityD;
    let maxDdComb = new Decimal(0);
    let lossStreak5 = 0;
    let lossStreak6 = 0;
    let regime: SimMarketRegime = profile.initialRegime;
    let prevDayShock: boolean = false;

    mcDayMatrix[0].push(Number(initialEquityD.toFixed(2)));

    for (let d = 1; d <= horizonDays; d++) {
      regime = nextMarkovRegime(regime, profile.transitions, pRng);
      const mods = getRegimeModifiers(regime, cfg.dynamic_adaptation_enabled);
      // GARCH-style persistent multi-day shock clustering
      const shockTriggerProb: number = prevDayShock
        ? 0.24
        : regime === 'VOL_LIQUIDATION_SHOCK'
        ? 0.30
        : 0.05;
      const dayShockNegative: boolean = !profile.zeroFriction && pRng() < shockTriggerProb;
      prevDayShock = dayShockNegative;

      const botRuns = [
        { isBot5: true, baseRate: profile.neon5TradesPerDay },
        { isBot5: false, baseRate: profile.neon6TradesPerDay },
      ];

      for (const b of botRuns) {
        const expected = b.baseRate * mods.freqScale * candleMods.freqMult;
        const count = Math.floor(expected) + (pRng() < expected - Math.floor(expected) ? 1 : 0);

        for (let t = 0; t < count; t++) {
          const curEq = b.isBot5 ? eq5 : eq6;
          if (curEq.lte(5)) continue;

          const out = simulateSingleRealisticTrade({
            isBot5: b.isBot5,
            curEq,
            initEq: halfEqD,
            peakEq: b.isBot5 ? peak5 : peak6,
            consecutiveLosses: b.isBot5 ? lossStreak5 : lossStreak6,
            regime,
            dayShockNegative,
            pathWrDrift,
            profile,
            pools: empiricalPools,
            cfg,
            dynamicCompounding,
            candleMods,
            rng: pRng,
          });

          if (!out.executed) continue;
          if (b.isBot5) {
            eq5 = Decimal.max(5, eq5.plus(out.netPnlD));
            if (eq5.gt(peak5)) peak5 = eq5;
            lossStreak5 = out.isWin ? 0 : lossStreak5 + 1;
          } else {
            eq6 = Decimal.max(5, eq6.plus(out.netPnlD));
            if (eq6.gt(peak6)) peak6 = eq6;
            lossStreak6 = out.isWin ? 0 : lossStreak6 + 1;
          }
        }
      }

      const combined = eq5.plus(eq6);
      if (combined.gt(peakComb)) peakComb = combined;
      const dd = peakComb.gt(0) ? peakComb.minus(combined).div(peakComb).mul(100) : new Decimal(0);
      if (dd.gt(maxDdComb)) maxDdComb = dd;
      mcDayMatrix[d].push(Number(combined.toFixed(2)));
    }

    const finalComb = eq5.plus(eq6);
    const finalNum = Number(finalComb.toFixed(2));
    const maxDdNum = Number(maxDdComb.toFixed(2));
    mcPathMeta.push({
      pathIdx: p,
      pathSeed,
      pathWrDrift,
      finalEquity: finalNum,
      maxDdPct: maxDdNum,
    });

    if (finalComb.gt(initialEquityD)) mcWinCount += 1;
    if (finalComb.gte(initialEquityD.mul(2))) mcDoubleCount += 1;
    if (maxDdNum >= 15) mcDeepDd15Count += 1;
    if (maxDdNum >= 20) mcDeepDd20Count += 1;
    if (finalComb.lte(initialEquityD.mul('0.90'))) mcLossGt10Count += 1;
  }

  const sortedByFinal = [...mcPathMeta].sort((a, b) => a.finalEquity - b.finalEquity);
  const sortedFinals = sortedByFinal.map((m) => m.finalEquity);
  const sortedDds = [...mcPathMeta].map((m) => m.maxDdPct).sort((a, b) => a - b);

  const p05Final = percentileSorted(sortedFinals, 5);
  const p10Final = percentileSorted(sortedFinals, 10);
  const p50Final = percentileSorted(sortedFinals, 50);
  const p90Final = percentileSorted(sortedFinals, 90);
  const medianMaxDd = percentileSorted(sortedDds, 50);
  const p90MaxDd = percentileSorted(sortedDds, 90);

  // 3. Anti-False-Hope Hero Path: Replay the EXACT P50 MEDIAN PATH from the 250-path ensemble
  //    (eliminates accidental cherry-picking of lucky 85th-percentile seeds!)
  const medianMeta = sortedByFinal[Math.floor(sortedByFinal.length / 2)];
  const rng = createRng(medianMeta.pathSeed);
  const heroWrDrift = medianMeta.pathWrDrift;

  const tracker5 = createBotTracker('BOT-05', 'NEON-5', 'Trend Hunter', halfEqD);
  const tracker6 = createBotTracker('BOT-06', 'NEON-6', 'Maker Arbiter', halfEqD);

  const equitySeries: NeonSimEquityPoint[] = [];
  const allTrades: NeonSimTradeRecord[] = [];
  const tradeNetPnls: number[] = [];
  const dailyReturns: number[] = [];

  let combinedPeakD = initialEquityD;
  let combinedMaxDdD = new Decimal(0);
  let prevCombinedD = initialEquityD;
  let fleetWinStreak = 0;
  let fleetLongestWinStreak = 0;
  let fleetLossStreak = 0;
  let fleetLongestLossStreak = 0;
  let tradeSeq = 1;
  let regime: SimMarketRegime = profile.initialRegime;
  let prevDayShock: boolean = false;
  const regimeDayCounts: Record<SimMarketRegime, number> = {
    TREND_EXPANSION: 0,
    BALANCED_ROTATION: 0,
    CHOP_WHIPSAW: 0,
    VOL_LIQUIDATION_SHOCK: 0,
  };

  const startDate = new Date();
  const fmtDayLabel = (offsetDays: number) => {
    const dt = new Date(startDate.getTime() + offsetDays * 86400 * 1000);
    const m = dt.toLocaleString('en-US', { month: 'short', timeZone: 'UTC' });
    const dayNum = dt.getUTCDate();
    return `${m} ${dayNum}`;
  };

  equitySeries.push({
    day: 0,
    label: 'Start',
    regime,
    combined_equity_usd: Number(initialEquityD.toFixed(2)),
    neon5_equity_usd: Number(tracker5.equity.toFixed(2)),
    neon6_equity_usd: Number(tracker6.equity.toFixed(2)),
    p10_equity_usd: Number(initialEquityD.toFixed(2)),
    p50_equity_usd: Number(initialEquityD.toFixed(2)),
    p90_equity_usd: Number(initialEquityD.toFixed(2)),
    combined_return_pct: 0,
    drawdown_pct: 0,
    cumulative_trades: 0,
  });

  const getRefPrice = (sym: string): number => {
    const live = req.tickers?.[sym]?.lastPrice;
    if (live && Number.isFinite(live) && live > 0) return live;
    return FALLBACK_PRICES[sym]?.price || 100;
  };

  const slDistPctD = new Decimal('0.012');

  // Consume the same first two RNG calls used for sampleStandardNormal(pRng) when generating pathWrDrift
  // so that the exact median path trajectory reproduces cleanly
  if (profile.epistemicSigma > 0) {
    sampleStandardNormal(rng);
  }

  for (let d = 1; d <= horizonDays; d++) {
    regime = nextMarkovRegime(regime, profile.transitions, rng);
    regimeDayCounts[regime] += 1;
    const mods = getRegimeModifiers(regime, cfg.dynamic_adaptation_enabled);
    const shockTriggerProb: number = prevDayShock
      ? 0.24
      : regime === 'VOL_LIQUIDATION_SHOCK'
      ? 0.30
      : 0.05;
    const dayShockNegative: boolean = !profile.zeroFriction && rng() < shockTriggerProb;
    prevDayShock = dayShockNegative;

    const botRuns: Array<{ tracker: BotSimTracker; isBot5: boolean; baseRate: number }> = [
      { tracker: tracker5, isBot5: true, baseRate: profile.neon5TradesPerDay },
      { tracker: tracker6, isBot5: false, baseRate: profile.neon6TradesPerDay },
    ];

    for (const { tracker, isBot5, baseRate } of botRuns) {
      const expected = baseRate * mods.freqScale * candleMods.freqMult;
      const count = Math.floor(expected) + (rng() < expected - Math.floor(expected) ? 1 : 0);

      for (let t = 0; t < count; t++) {
        if (tracker.equity.lte(5)) continue;

        const out = simulateSingleRealisticTrade({
          isBot5,
          curEq: tracker.equity,
          initEq: tracker.initialEquity,
          peakEq: tracker.peakEquity,
          consecutiveLosses: tracker.consecutiveLosses,
          regime,
          dayShockNegative,
          pathWrDrift: heroWrDrift,
          profile,
          pools: empiricalPools,
          cfg,
          dynamicCompounding,
          candleMods,
          rng,
        });

        if (!out.executed) {
          if (out.missedWinLimit) tracker.missedLimitFills += 1;
          continue;
        }

        if (out.throttledByGuard) tracker.throttledTrades += 1;
        if (out.chaseTakerConverted) tracker.chaseTakerConversions += 1;
        if (out.stopHuntWickout) tracker.stopHuntWickouts += 1;
        if (out.fatTailSlEvent) tracker.fatTailSlEvents += 1;
        if (out.apiGlitchEvent) tracker.apiGlitchEvents += 1;

        tracker.equity = Decimal.max(5, tracker.equity.plus(out.netPnlD));
        if (tracker.equity.gt(tracker.peakEquity)) tracker.peakEquity = tracker.equity;
        const botDdD = tracker.peakEquity.gt(0)
          ? tracker.peakEquity.minus(tracker.equity).div(tracker.peakEquity).mul(100)
          : new Decimal(0);
        if (botDdD.gt(tracker.maxDdPct)) tracker.maxDdPct = botDdD;

        tracker.trades += 1;
        tracker.sumR = tracker.sumR.plus(out.rMultipleD);
        tracker.grossBeforeFriction = tracker.grossBeforeFriction.plus(out.grossPnlD);
        tracker.feesPaid = tracker.feesPaid.plus(out.feeUsdD);
        tracker.slippagePaid = tracker.slippagePaid.plus(out.slippageUsdD);
        tracker.fundingPaid = tracker.fundingPaid.plus(out.fundingUsdD);
        tracker.adverseSelectionDrag = tracker.adverseSelectionDrag.plus(out.adverseSelectionUsdD);
        tracker.takerFeesAlt = tracker.takerFeesAlt.plus(out.takerAltFeeD);
        tracker.totalNotional = tracker.totalNotional.plus(out.notionalD);
        tracker.totalLegs += 2;
        if (out.entryType === 'MAKER') tracker.makerLegs += 1;
        if (out.exitType === 'MAKER') tracker.makerLegs += 1;
        if (out.exitReason === 'PROTECTIVE_SL_TAKER' || out.exitReason === 'STOP_HUNT_WICKOUT') {
          tracker.slFillsCount += 1;
        }

        tradeNetPnls.push(out.netPnlD.toNumber());

        if (out.netPnlD.gt(0)) {
          tracker.wins += 1;
          tracker.grossProfit = tracker.grossProfit.plus(out.netPnlD);
          if (out.netPnlD.gt(tracker.bestTrade)) tracker.bestTrade = out.netPnlD;
          tracker.currentWinStreak += 1;
          if (tracker.currentWinStreak > tracker.longestWinStreak) {
            tracker.longestWinStreak = tracker.currentWinStreak;
          }
          tracker.consecutiveLosses = 0;

          fleetWinStreak += 1;
          if (fleetWinStreak > fleetLongestWinStreak) fleetLongestWinStreak = fleetWinStreak;
          fleetLossStreak = 0;
        } else {
          tracker.losses += 1;
          tracker.grossLoss = tracker.grossLoss.plus(out.netPnlD.abs());
          if (out.netPnlD.lt(tracker.worstTrade)) tracker.worstTrade = out.netPnlD;
          tracker.currentWinStreak = 0;
          tracker.consecutiveLosses += 1;
          if (tracker.consecutiveLosses > tracker.longestLossStreak) {
            tracker.longestLossStreak = tracker.consecutiveLosses;
          }

          fleetLossStreak += 1;
          if (fleetLossStreak > fleetLongestLossStreak) fleetLongestLossStreak = fleetLossStreak;
          fleetWinStreak = 0;
        }

        // Cosmetic display fields (use deterministic hash of tradeSeq so RNG stream stays 100% locked to MC path!)
        const sym = NEON_CORE_UNIVERSE[tradeSeq % NEON_CORE_UNIVERSE.length];
        const side: 'LONG' | 'SHORT' =
          regime === 'TREND_EXPANSION'
            ? tradeSeq % 4 !== 0
              ? 'LONG'
              : 'SHORT'
            : regime === 'VOL_LIQUIDATION_SHOCK'
            ? tradeSeq % 3 !== 0
              ? 'SHORT'
              : 'LONG'
            : tradeSeq % 2 === 0
            ? 'LONG'
            : 'SHORT';
        const refPx = getRefPrice(sym);
        const driftFactor = 1 + (((tradeSeq * 37) % 100) / 100 - 0.5) * 0.06;
        const entryD = new Decimal(String(refPx)).mul(new Decimal(String(driftFactor)));
        const pctMoveD = slDistPctD.mul(out.rMultipleD);
        const exitD =
          side === 'LONG'
            ? entryD.mul(new Decimal(1).plus(pctMoveD))
            : entryD.mul(new Decimal(1).minus(pctMoveD));

        const combinedAfterD = tracker5.equity.plus(tracker6.equity);
        allTrades.push({
          trade_id: `NREAL-${String(tradeSeq++).padStart(4, '0')}`,
          day: d,
          timestamp_label: `Day ${d} · ${fmtDayLabel(d)}`,
          regime,
          bot_id: tracker.botId,
          bot_name: tracker.botName,
          symbol: sym,
          side,
          entry_type: out.entryType,
          exit_type: out.exitType,
          entry_price: Number(entryD.toPrecision(6)),
          exit_price: Number(exitD.toPrecision(6)),
          notional_usd: Number(out.notionalD.toFixed(2)),
          r_multiple: Number(out.rMultipleD.toFixed(2)),
          fee_usd: Number(out.feeUsdD.toFixed(2)),
          slippage_usd: Number(out.slippageUsdD.toFixed(2)),
          funding_usd: Number(out.fundingUsdD.toFixed(2)),
          net_pnl_usd: Number(out.netPnlD.toFixed(2)),
          equity_after_usd: Number(combinedAfterD.toFixed(2)),
          exit_reason: out.exitReason,
          is_win: out.netPnlD.gt(0),
        });
      }
    }

    const combinedD = tracker5.equity.plus(tracker6.equity);
    if (combinedD.gt(combinedPeakD)) combinedPeakD = combinedD;
    const ddD = combinedPeakD.gt(0)
      ? combinedPeakD.minus(combinedD).div(combinedPeakD).mul(100)
      : new Decimal(0);
    if (ddD.gt(combinedMaxDdD)) combinedMaxDdD = ddD;

    const dailyRet = prevCombinedD.gt(0)
      ? combinedD.minus(prevCombinedD).div(prevCombinedD).toNumber()
      : 0;
    dailyReturns.push(dailyRet);
    prevCombinedD = combinedD;

    const sortedDay = [...mcDayMatrix[d]].sort((a, b) => a - b);
    const retPctD = initialEquityD.gt(0)
      ? combinedD.minus(initialEquityD).div(initialEquityD).mul(100)
      : new Decimal(0);

    equitySeries.push({
      day: d,
      label: fmtDayLabel(d),
      regime,
      combined_equity_usd: Number(combinedD.toFixed(2)),
      neon5_equity_usd: Number(tracker5.equity.toFixed(2)),
      neon6_equity_usd: Number(tracker6.equity.toFixed(2)),
      p10_equity_usd: percentileSorted(sortedDay, 10),
      p50_equity_usd: percentileSorted(sortedDay, 50),
      p90_equity_usd: percentileSorted(sortedDay, 90),
      combined_return_pct: Number(retPctD.toFixed(2)),
      drawdown_pct: Number(ddD.neg().toFixed(2)),
      cumulative_trades: tracker5.trades + tracker6.trades,
    });
  }

  // 4. Aggregate Fleet Telemetry & Friction Waterfall (Exact Decimal)
  const bot5Summary = finalizeBotSummary(tracker5);
  const bot6Summary = finalizeBotSummary(tracker6);

  const finalFleetD = tracker5.equity.plus(tracker6.equity);
  const fleetNetPnlD = finalFleetD.minus(initialEquityD);
  const fleetRetPctD = initialEquityD.gt(0)
    ? fleetNetPnlD.div(initialEquityD).mul(100)
    : new Decimal(0);
  const totalTrades = tracker5.trades + tracker6.trades;
  const totalWins = tracker5.wins + tracker6.wins;
  const totalLosses = tracker5.losses + tracker6.losses;
  const fleetWrD =
    totalTrades > 0 ? new Decimal(totalWins).div(totalTrades).mul(100) : new Decimal(0);
  const fleetGrossProfitD = tracker5.grossProfit.plus(tracker6.grossProfit);
  const fleetGrossLossD = tracker5.grossLoss.plus(tracker6.grossLoss);
  const fleetPfD = fleetGrossLossD.gt(0)
    ? fleetGrossProfitD.div(fleetGrossLossD)
    : fleetGrossProfitD.gt(0)
    ? new Decimal(9.99)
    : new Decimal(0);
  const fleetExpD = totalTrades > 0 ? fleetNetPnlD.div(totalTrades) : new Decimal(0);

  const grossBeforeFrictionD = tracker5.grossBeforeFriction.plus(tracker6.grossBeforeFriction);
  const totalFeesD = tracker5.feesPaid.plus(tracker6.feesPaid);
  const totalSlippageD = tracker5.slippagePaid.plus(tracker6.slippagePaid);
  const totalFundingD = tracker5.fundingPaid.plus(tracker6.fundingPaid);
  const totalAdverseD = tracker5.adverseSelectionDrag.plus(tracker6.adverseSelectionDrag);
  const totalFrictionD = totalFeesD.plus(totalSlippageD).plus(totalFundingD);
  const totalTakerAltD = tracker5.takerFeesAlt.plus(tracker6.takerFeesAlt);
  const makerSavingsD = Decimal.max(0, totalTakerAltD.minus(totalFeesD));
  const totalNotionalD = tracker5.totalNotional.plus(tracker6.totalNotional);
  const totalLegs = tracker5.totalLegs + tracker6.totalLegs;
  const totalMakerLegs = tracker5.makerLegs + tracker6.makerLegs;
  const makerFillRatioPct =
    totalLegs > 0 ? Number(new Decimal(totalMakerLegs).div(totalLegs).mul(100).toFixed(1)) : 0;
  const avgBlendedCostBps = totalNotionalD.gt(0)
    ? Number(totalFrictionD.div(totalNotionalD).mul(10000).toFixed(1))
    : 0;

  let sharpeAnn = 0;
  if (dailyReturns.length > 2) {
    const mean = dailyReturns.reduce((a, b) => a + b, 0) / dailyReturns.length;
    const variance =
      dailyReturns.reduce((a, b) => a + (b - mean) * (b - mean), 0) / dailyReturns.length;
    const std = Math.sqrt(variance);
    if (std > 1e-8) {
      sharpeAnn = Number(((mean / std) * Math.sqrt(365)).toFixed(2));
    }
  }

  // 5. Statistical Honesty & Anti-False-Hope Audit (Exact Decimal + Student-t + Deflated Sharpe)
  const avgWinUsdD = totalWins > 0 ? fleetGrossProfitD.div(totalWins) : new Decimal(0);
  const avgLossUsdD = totalLosses > 0 ? fleetGrossLossD.div(totalLosses) : new Decimal(0);
  const breakevenWrD = avgWinUsdD.plus(avgLossUsdD).gt(0)
    ? avgLossUsdD.div(avgWinUsdD.plus(avgLossUsdD)).mul(100)
    : new Decimal(50);
  const edgeMarginPp = Number(fleetWrD.minus(breakevenWrD).toFixed(1));

  // One-sided t-test on per-trade net PnL (H0: mean net PnL <= 0)
  let tStat = 0;
  if (tradeNetPnls.length >= 5) {
    const n = tradeNetPnls.length;
    const mean = tradeNetPnls.reduce((a, b) => a + b, 0) / n;
    const varSum = tradeNetPnls.reduce((a, b) => a + (b - mean) * (b - mean), 0) / Math.max(1, n - 1);
    const se = Math.sqrt(varSum / n);
    if (se > 1e-9) {
      tStat = Number((mean / se).toFixed(2));
    }
  }
  const pValOneSided = Number(Math.max(0.0001, Math.min(0.9999, 1 - normalCdf(tStat))).toFixed(4));
  const isStatSig = tStat >= 1.65 && pValOneSided < 0.05;

  // Deflated Sharpe Ratio (Bailey & López de Prado multiple-testing haircut across M=12 trials)
  const expectedMaxSrNull = 0.65; // Approx E[max SR] under null for M=12 configurations over ~90d
  const dsr = Number(
    Math.max(0, Math.min(1, normalCdf((sharpeAnn - expectedMaxSrNull) * Math.sqrt(Math.max(1, horizonDays) / 365)))).toFixed(2)
  );

  const calcRet = (eq: number) =>
    Number(new Decimal(String(eq)).minus(initialEquityD).div(initialEquityD).mul(100).toFixed(2));
  const mcWinProbPct = Number(new Decimal(mcWinCount).div(mcPaths).mul(100).toFixed(1));
  const p05RetPct = calcRet(p05Final);
  const p10RetPct = calcRet(p10Final);
  const p50RetPct = calcRet(p50Final);
  const p90RetPct = calcRet(p90Final);

  const frictionErosionPct = grossBeforeFrictionD.gt(0)
    ? Number(Decimal.min(999, totalFrictionD.div(grossBeforeFrictionD).mul(100)).toFixed(1))
    : totalFrictionD.gt(0)
    ? 100
    : 0;

  // Honest Ensemble-Anchored Verdict & Grade (NEVER based on a single lucky path!)
  let honestyGrade: HonestyGrade;
  let honestyLabel: string;
  let verdictExplanation: string;
  let verdict: NeonWinSimulationPayload['verdict'];

  if (profile.zeroFriction) {
    honestyGrade = 'BACKTEST_ILLUSION_WARNING';
    honestyLabel = 'ZERO-FRICTION ILLUSION (NOT LIVE-TRADABLE)';
    verdict = p50RetPct >= 15 ? 'STRONG_WIN' : p50RetPct > 2 ? 'STEADY_WIN' : 'FLAT_CONTESTED';
    verdictExplanation = `Unrealistic upper bound: strips out VIP0 5 bps taker fees, stop-loss cascade slippage, 8h funding, toxic maker fills, and 25% OOS alpha decay. Compare against Live-Calibrated mode to see true friction loss.`;
  } else if (p50RetPct < -1.0 || mcWinProbPct < 42) {
    honestyGrade = 'NEGATIVE_EXPECTANCY_TRAP';
    honestyLabel = 'NEGATIVE EXPECTANCY AFTER FRICTION';
    verdict = 'DRAWDOWN';
    verdictExplanation = `Ensemble median loses ${Math.abs(p50RetPct).toFixed(2)}% over ${horizonDays}D (only ${mcWinProbPct}% of 250 worlds finish positive). All-in Binance friction (${avgBlendedCostBps} bps/trade, ${frictionErosionPct}% erosion) overwhelms raw signal edge (WR margin ${edgeMarginPp >= 0 ? '+' : ''}${edgeMarginPp} pp). Do NOT scale live capital under these parameters.`;
  } else if (mcWinProbPct < 55 || pValOneSided >= 0.15 || p50RetPct <= 1.5) {
    honestyGrade = 'NO_PROVEN_EDGE';
    honestyLabel = 'NO STATISTICALLY PROVEN EDGE (COIN-FLIP ZONE)';
    verdict = 'FLAT_CONTESTED';
    verdictExplanation = `Ensemble median is ${p50RetPct >= 0 ? '+' : ''}${p50RetPct.toFixed(2)}% with ${mcWinProbPct}% P(Win) and p=${pValOneSided.toFixed(3)} (t=${tStat}). Result is statistically indistinguishable from noise after VIP0 fees & slippage. Requires tighter entry selectivity or higher maker fill ratio before deploying real risk.`;
  } else if (!isStatSig || mcWinProbPct < 65) {
    honestyGrade = 'MARGINAL_FRICTION_BOUND';
    honestyLabel = 'MARGINAL EDGE — FRICTION SENSITIVE';
    verdict = 'STEADY_WIN';
    verdictExplanation = `Modest positive median (${p50RetPct >= 0 ? '+' : ''}${p50RetPct.toFixed(2)}%, ${mcWinProbPct}% P(Win)), but statistical significance is borderline (t=${tStat}, p=${pValOneSided.toFixed(3)}, DSR=${dsr}). A +3 bps slippage spike or regime shift wipes out the ${edgeMarginPp >= 0 ? '+' : ''}${edgeMarginPp} pp WR margin.`;
  } else {
    honestyGrade = 'STATISTICALLY_VIABLE';
    honestyLabel = 'STATISTICALLY VIABLE UNDER LIVE FRICTION';
    verdict = 'STRONG_WIN';
    verdictExplanation = `Survives 25% OOS decay, VIP0 fees, toxic maker fills, and fat-tail SL slippage: ${mcWinProbPct}% P(Win), P50 +${p50RetPct.toFixed(2)}%, t=${tStat} (p=${pValOneSided.toFixed(3)}). Still monitor P05 tail (${p05RetPct.toFixed(2)}%) and live Reality Gap.`;
  }

  // Rank Top 3 Quantified Alpha Leaks
  const fricDenom = totalFrictionD.gt(0) ? totalFrictionD : new Decimal(1);
  const leakCandidates: AlphaLeakItem[] = [
    {
      label: 'Binance VIP0 Fees (2/5 bps)',
      cost_usd: Number(totalFeesD.toFixed(2)),
      share_of_friction_pct: Number(totalFeesD.div(fricDenom).mul(100).toFixed(1)),
      detail: `${makerFillRatioPct}% maker legs (${(100 - makerFillRatioPct).toFixed(1)}% taker)`,
    },
    {
      label: 'SL Cascade & Spread Slippage',
      cost_usd: Number(totalSlippageD.toFixed(2)),
      share_of_friction_pct: Number(totalSlippageD.div(fricDenom).mul(100).toFixed(1)),
      detail: `${tracker5.fatTailSlEvents + tracker6.fatTailSlEvents} fat-tail SL jumps · ${tracker5.apiGlitchEvents + tracker6.apiGlitchEvents} API lag events`,
    },
    {
      label: '8h Perpetual Funding Carry',
      cost_usd: Number(totalFundingD.toFixed(2)),
      share_of_friction_pct: Number(totalFundingD.div(fricDenom).mul(100).toFixed(1)),
      detail: 'Discrete 00/08/16 UTC crowded trend funding crossings',
    },
    {
      label: 'Adverse Selection & Chase Drag',
      cost_usd: Number(totalAdverseD.toFixed(2)),
      share_of_friction_pct: Number(totalAdverseD.div(fricDenom).mul(100).toFixed(1)),
      detail: `${tracker5.chaseTakerConversions + tracker6.chaseTakerConversions} chase takers · ${tracker5.stopHuntWickouts + tracker6.stopHuntWickouts} stop-hunt wicks`,
    },
  ].sort((a, b) => b.cost_usd - a.cost_usd);

  const pctDays = (n: number) => Number(((n / Math.max(1, horizonDays)) * 100).toFixed(1));
  const scenarioTagLabel =
    candlestickMode === 'OFF' ? profile.label : `${profile.label} · ${candleMods.label}`;

  const realityGap = computeNeonRealityGap({
    scenario,
    scenario_label: scenarioTagLabel,
    trades: totalTrades,
    wins: totalWins,
    losses: totalLosses,
    gross_profit_usd: fleetGrossProfitD,
    gross_loss_usd: fleetGrossLossD,
    gross_before_friction_usd: grossBeforeFrictionD,
    fees_usd: totalFeesD,
    slippage_usd: totalSlippageD,
    funding_usd: totalFundingD,
    net_pnl_usd: fleetNetPnlD,
    total_notional_usd: totalNotionalD,
    maker_fill_ratio_pct: makerFillRatioPct,
    sl_fills_count: tracker5.slFillsCount + tracker6.slFillsCount,
  });

  return {
    simulation_id: `NEON-REAL-${Date.now().toString(36).toUpperCase()}`,
    timestamp_utc: new Date().toISOString(),
    scenario,
    scenario_label: scenarioTagLabel,
    scenario_description: profile.description,
    seed,
    horizon_days: horizonDays,
    initial_equity_usd: Number(initialEquityD.toFixed(2)),
    dynamic_compounding: dynamicCompounding,
    candlestick_mode: candlestickMode,
    candlestick_mode_label: candleMods.label,
    verdict,
    empirical_anchor: {
      historical_bars: empiricalCurve.series.length,
      historical_trades: empiricalCurve.summary.total_trades,
      historical_win_rate_pct: empiricalCurve.summary.win_rate_pct,
      historical_net_pnl_usd: empiricalCurve.summary.neon_final_pnl_usd,
      historical_alpha_vs_bh_usd: empiricalCurve.summary.alpha_spread_usd,
      bootstrapped_win_r_samples: empiricalPools.ohlcvWinRs.length + empiricalPools.liveWinRs.length,
      bootstrapped_loss_r_samples: empiricalPools.ohlcvLossRs.length + empiricalPools.liveLossRs.length,
      live_ledger_trades: empiricalPools.liveTradesCount,
      live_ledger_win_rate_pct: empiricalPools.liveRawWinRatePct,
      shrunk_base_win_prob_pct: Number((empiricalPools.baseWinProb * 100).toFixed(1)),
    },
    execution_friction: {
      realism_mode: profile.zeroFriction
        ? 'THEORETICAL_ZERO_FRICTION'
        : 'NEAR_REALISTIC_BINANCE_FUTURES',
      gross_pnl_before_friction_usd: Number(grossBeforeFrictionD.toFixed(2)),
      exchange_fees_usd: Number(totalFeesD.toFixed(2)),
      slippage_cost_usd: Number(totalSlippageD.toFixed(2)),
      funding_cost_usd: Number(totalFundingD.toFixed(2)),
      adverse_selection_drag_usd: Number(totalAdverseD.toFixed(2)),
      total_friction_drag_usd: Number(totalFrictionD.toFixed(2)),
      friction_pct_of_initial: Number(totalFrictionD.div(initialEquityD).mul(100).toFixed(2)),
      missed_limit_fills: tracker5.missedLimitFills + tracker6.missedLimitFills,
      chase_taker_conversions: tracker5.chaseTakerConversions + tracker6.chaseTakerConversions,
      stop_hunt_wickouts: tracker5.stopHuntWickouts + tracker6.stopHuntWickouts,
      fat_tail_sl_events: tracker5.fatTailSlEvents + tracker6.fatTailSlEvents,
      api_glitch_events: tracker5.apiGlitchEvents + tracker6.apiGlitchEvents,
      maker_fill_ratio_pct: makerFillRatioPct,
      avg_blended_cost_bps_per_trade: avgBlendedCostBps,
      bleed_guard_throttled_trades: tracker5.throttledTrades + tracker6.throttledTrades,
      regime_day_share_pct: {
        trend: pctDays(regimeDayCounts.TREND_EXPANSION),
        balanced: pctDays(regimeDayCounts.BALANCED_ROTATION),
        chop: pctDays(regimeDayCounts.CHOP_WHIPSAW),
        vol_shock: pctDays(regimeDayCounts.VOL_LIQUIDATION_SHOCK),
      },
    },
    anti_false_hope: {
      honesty_grade: honestyGrade,
      honesty_label: honestyLabel,
      verdict_explanation: verdictExplanation,
      representative_path_type: 'ENSEMBLE_MEDIAN_P50',
      selected_median_path_index: medianMeta.pathIdx,
      breakeven_win_rate_pct: Number(breakevenWrD.toFixed(1)),
      simulated_net_win_rate_pct: Number(fleetWrD.toFixed(1)),
      edge_margin_pp: edgeMarginPp,
      t_statistic: tStat,
      p_value_one_sided: pValOneSided,
      is_statistically_significant: isStatSig,
      deflated_sharpe_ratio: dsr,
      oos_alpha_decay_pct: Number((profile.oosAlphaDecayFrac * 100).toFixed(0)),
      live_ledger_blend_weight_pct: Number((profile.liveLedgerBlendWeight * 100).toFixed(0)),
      live_ledger_sample_trades: empiricalPools.liveTradesCount,
      epistemic_wr_sigma_pp: Number((profile.epistemicSigma * 100).toFixed(1)),
      friction_erosion_pct: frictionErosionPct,
      fee_schedule_label: profile.zeroFriction
        ? 'Theoretical 2.0/2.0 bps Maker'
        : 'Binance USD-M VIP0 (2.0 M / 5.0 T bps)',
      top_alpha_leaks: leakCandidates.slice(0, 3),
    },
    reality_gap: realityGap,
    fleet_summary: {
      final_equity_usd: Number(finalFleetD.toFixed(2)),
      net_pnl_usd: Number(fleetNetPnlD.toFixed(2)),
      return_pct: Number(fleetRetPctD.toFixed(2)),
      total_trades: totalTrades,
      total_wins: totalWins,
      total_losses: totalLosses,
      win_rate_pct: Number(fleetWrD.toFixed(1)),
      profit_factor: Number(Decimal.min(9.99, fleetPfD).toFixed(2)),
      expectancy_usd: Number(fleetExpD.toFixed(2)),
      max_drawdown_pct: Number(combinedMaxDdD.toFixed(2)),
      sharpe_annualized: sharpeAnn,
      total_fees_usd: Number(totalFeesD.toFixed(2)),
      maker_fee_savings_usd: Number(makerSavingsD.toFixed(2)),
      longest_win_streak: fleetLongestWinStreak,
      longest_loss_streak: fleetLongestLossStreak,
      active_regime: regime,
    },
    bots: {
      neon5: bot5Summary,
      neon6: bot6Summary,
    },
    monte_carlo: {
      paths: mcPaths,
      win_probability_pct: mcWinProbPct,
      prob_double_account_pct: Number(new Decimal(mcDoubleCount).div(mcPaths).mul(100).toFixed(1)),
      prob_drawdown_gt_15pct: Number(new Decimal(mcDeepDd15Count).div(mcPaths).mul(100).toFixed(1)),
      prob_drawdown_gt_20pct: Number(new Decimal(mcDeepDd20Count).div(mcPaths).mul(100).toFixed(1)),
      prob_loss_gt_10pct: Number(new Decimal(mcLossGt10Count).div(mcPaths).mul(100).toFixed(1)),
      p05_final_equity_usd: p05Final,
      p10_final_equity_usd: p10Final,
      p50_final_equity_usd: p50Final,
      p90_final_equity_usd: p90Final,
      p05_return_pct: p05RetPct,
      p10_return_pct: p10RetPct,
      p50_return_pct: p50RetPct,
      p90_return_pct: p90RetPct,
      median_max_dd_pct: medianMaxDd,
      p90_max_dd_pct: p90MaxDd,
    },
    equity_series: equitySeries,
    recent_trades: allTrades.slice(-20).reverse(),
  };
}

const CANDLESTICK_BENCHMARK_TTL_MS = 90_000;
const candlestickBenchmarkCache = new Map<
  string,
  { expiresAt: number; data: CandlestickModeBenchmark[] }
>();
const candlestickBenchmarkInFlight = new Map<string, Promise<CandlestickModeBenchmark[]>>();

/**
 * Exact-Decimal A/B Comparison across all 3 Candlestick Decision Modes under identical seed/horizon.
 * Cached by deterministic inputs and yielded across modes so Express remains responsive (<15ms).
 */
export async function computeCandlestickModeBenchmarks(
  req: Omit<NeonWinSimRequest, 'candlestick_mode'> = {}
): Promise<CandlestickModeBenchmark[]> {
  const scenario = req.scenario || 'REALISTIC_LIVE_FRICTION';
  const initialEquity = req.initial_equity_usd ?? 1000;
  const horizonDays = req.horizon_days ?? 90;
  const seed = req.seed ?? 20261121;
  const dynamicCompounding = req.dynamic_compounding ?? true;
  const cfg = req.config || loadNeonConfig();
  const cacheKey = [
    scenario,
    initialEquity,
    horizonDays,
    seed,
    dynamicCompounding ? '1' : '0',
    JSON.stringify(cfg),
  ].join('|');

  const now = Date.now();
  const cached = candlestickBenchmarkCache.get(cacheKey);
  if (cached && cached.expiresAt > now) {
    return cached.data;
  }

  const pending = candlestickBenchmarkInFlight.get(cacheKey);
  if (pending) {
    return pending;
  }

  const computePromise = (async () => {
    const modes: CandlestickDecisionMode[] = ['OFF', 'VETO_CONFIRM', 'DIRECT_TRIGGER'];
    const sims: NeonWinSimulationPayload[] = [];
    for (const mode of modes) {
      sims.push(
        await runNeonWinSimulation({
          ...req,
          config: cfg,
          scenario,
          initial_equity_usd: initialEquity,
          horizon_days: horizonDays,
          seed,
          dynamic_compounding: dynamicCompounding,
          candlestick_mode: mode,
        })
      );
      await new Promise<void>((resolve) => setImmediate(resolve));
    }

    const initEqD = new Decimal(String(initialEquity));
    const offPnlD = new Decimal(String(sims[0].fleet_summary.net_pnl_usd));
    const offMcP50D = new Decimal(String(sims[0].monte_carlo.p50_final_equity_usd)).minus(initEqD);

    const results = sims.map((sim, idx) => {
      const mode = modes[idx];
      const mods = getCandlestickModeModifiers(mode);
      const rgAll = sim.reality_gap.cohorts.ALL_LIVE;
      const simSnap = rgAll.simulated;
      const deltaD = new Decimal(String(sim.fleet_summary.net_pnl_usd)).minus(offPnlD);
      const mcP50PnlD = new Decimal(String(sim.monte_carlo.p50_final_equity_usd)).minus(initEqD);
      const deltaMcP50D = mcP50PnlD.minus(offMcP50D);
      return {
        mode,
        label: mods.label,
        role_summary: mods.roleSummary,
        net_pnl_usd: sim.fleet_summary.net_pnl_usd,
        return_pct: sim.fleet_summary.return_pct,
        mc_p50_pnl_usd: Number(mcP50PnlD.toFixed(2)),
        mc_p50_return_pct: sim.monte_carlo.p50_return_pct,
        mc_win_prob_pct: sim.monte_carlo.win_probability_pct,
        mc_median_dd_pct: sim.monte_carlo.median_max_dd_pct,
        delta_mc_p50_vs_off_usd: Number(deltaMcP50D.toFixed(2)),
        trades: sim.fleet_summary.total_trades,
        win_rate_pct: sim.fleet_summary.win_rate_pct,
        profit_factor: sim.fleet_summary.profit_factor,
        max_drawdown_pct: sim.fleet_summary.max_drawdown_pct,
        fee_drag_pct: simSnap.fee_drag_pct,
        fee_bps: simSnap.fee_bps,
        slippage_bps: simSnap.slippage_bps,
        total_friction_bps: simSnap.total_friction_bps,
        calibration_score_pct: rgAll.calibration_score_pct,
        delta_pnl_vs_off_usd: Number(deltaD.toFixed(2)),
        recommended: mode === 'VETO_CONFIRM',
      };
    });

    candlestickBenchmarkCache.set(cacheKey, {
      expiresAt: Date.now() + CANDLESTICK_BENCHMARK_TTL_MS,
      data: results,
    });
    return results;
  })();

  candlestickBenchmarkInFlight.set(cacheKey, computePromise);
  try {
    return await computePromise;
  } finally {
    candlestickBenchmarkInFlight.delete(cacheKey);
  }
}
