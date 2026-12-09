// =====================================================================
// VIEW 1: MACRO DASHBOARD, CONSOLIDATED LEDGER & GLOBAL SYSTEM CONTROLS
// =====================================================================
window._dashLivePositionsSig = '';
window._dashLiveTradesSig = '';

function toggleDashboardViewMode() {
    dashPortfolioViewMode = 'LIVE';
    loadMacroOverview();
    if (typeof loadLiveDashboard === 'function') loadLiveDashboard();
}

function renderMacroPortfolioLive(data) {
    if (dashPortfolioViewMode !== 'LIVE') return;

    const acct = data.live_account || {};
    const positions = acct.positions || [];
    window._latestLivePositions = positions;

    const wallet = Number(acct.total_wallet_balance_usd || 0);
    const avail = Number(acct.available_balance_usd || 0);
    const unreal = Number(acct.unrealized_pnl_usd || 0);
    const margin = Number(acct.margin_ratio_pct || 0);
    const bnbBal = Number(acct.bnb_balance || 0);
    const bnbActive = Boolean(acct.bnb_fee_discount_active);

    const dashErrBanner = document.getElementById('dash-live-api-error-banner');
    const dashErrText = document.getElementById('dash-live-api-error-text');
    const dashIpCode = document.getElementById('dash-live-detected-ip');
    const hasError = !acct.connected && (data.error || (data.last_cycle && data.last_cycle.error));
    if (hasError) {
        const errMsg = data.error || (data.last_cycle ? data.last_cycle.error : '');
        if (dashErrBanner) {
            dashErrBanner.style.display = 'flex';
            if (dashErrText) dashErrText.textContent = errMsg;
            const match = errMsg.match(/request ip:\s*([0-9.]+)/i);
            if (match && dashIpCode) dashIpCode.textContent = match[1];
        }
    } else if (dashErrBanner) {
        dashErrBanner.style.display = 'none';
    }

    const dTitle = document.getElementById('dash-portfolio-title');
    const dBadge = document.getElementById('dash-portfolio-mode-badge');
    const dLiveSec = document.getElementById('dash-live-positions-section');
    const dTradesSec = document.getElementById('dash-live-trades-section');

    if (dTitle) dTitle.innerHTML = 'Real Live Trading & Binance Portfolio Audit';
    if (dBadge) {
        dBadge.innerHTML = '🔴 REAL LIVE CAPITAL ACTIVE (Binance Futures ISOLATED)';
        dBadge.style.color = '#ff7b72';
        dBadge.style.background = 'rgba(255, 82, 82, 0.15)';
        dBadge.style.borderColor = 'rgba(255, 82, 82, 0.4)';
    }
    if (dLiveSec) dLiveSec.style.display = 'block';
    if (dTradesSec) dTradesSec.style.display = 'block';

    const cardEquityTitle = document.getElementById('dash-card-equity-title');
    const cardPnlTitle = document.getElementById('dash-card-pnl-title');
    const cardWinlossTitle = document.getElementById('dash-card-winloss-title');
    const cardPfTitle = document.getElementById('dash-card-pf-title');
    if (cardEquityTitle) cardEquityTitle.textContent = 'Total Futures Wallet';
    if (cardPnlTitle) cardPnlTitle.textContent = 'Total Unrealized PnL';
    if (cardWinlossTitle) cardWinlossTitle.textContent = 'Active Live Positions';
    if (cardPfTitle) cardPfTitle.textContent = 'BNB Fee Buffer';

    const dEquity = document.getElementById('dash-paper-equity');
    const dStarting = document.getElementById('dash-paper-starting');
    const dPnl = document.getElementById('dash-paper-pnl');
    const dPnlPct = document.getElementById('dash-paper-pnl-pct');
    const dWinLoss = document.getElementById('dash-paper-winloss');
    const dWinRate = document.getElementById('dash-paper-winrate-badge');
    const dTotal = document.getElementById('dash-paper-total-trades');
    const dPF = document.getElementById('dash-paper-profitfactor');
    const dPfSub = document.getElementById('dash-card-pf-sub');
    const dFeeDrag = document.getElementById('dash-paper-fee-drag');

    if (dEquity) {
        dEquity.textContent = `$${wallet.toFixed(2)} USDT`;
        dEquity.style.color = '#00E676';
    }
    if (dStarting) dStarting.textContent = `Available Margin: $${avail.toFixed(2)} USDT`;
    if (dPnl) {
        dPnl.textContent = `${unreal >= 0 ? '+' : ''}$${unreal.toFixed(2)} USDT`;
        dPnl.style.color = unreal > 0 ? '#3fb950' : (unreal < 0 ? '#f85149' : '#8b949e');
    }
    if (dPnlPct) dPnlPct.textContent = `Margin Ratio: ${margin.toFixed(2)}% (SAFE)`;
    if (dFeeDrag) dFeeDrag.textContent = 'Mark-to-Market Live Valuation';
    if (dWinLoss) dWinLoss.textContent = `${positions.length} Active Contracts`;
    if (dWinRate) dWinRate.textContent = 'Margin: ISOLATED';
    if (dTotal) dTotal.textContent = 'Max Lev: 5x';
    if (dPF) dPF.textContent = `${bnbBal.toFixed(4)} BNB`;
    if (dPfSub) dPfSub.textContent = bnbActive ? '⚡ 10% Taker Discount Active' : 'Standard USDT Fee Deduction';

    const posTbody = document.getElementById('dash-live-positions-tbody');
    if (posTbody) {
        const posSig = positions.map(p => `${p.symbol}:${p.position_amt}:${p.entry_price}:${p.mark_price}:${p.unrealized_pnl_usd}`).join('|');
        if (window._dashLivePositionsSig !== posSig) {
            window._dashLivePositionsSig = posSig;
            posTbody.innerHTML = '';
            if (positions.length === 0) {
                posTbody.innerHTML = `
                    <tr>
                        <td colspan="11" style="text-align: center; color: var(--text-muted); padding: 18px;">
                            No active positions currently held on Binance Futures. Screening universe for entries.
                        </td>
                    </tr>
                `;
            } else {
                positions.forEach(p => {
                    const tr = document.createElement('tr');
                    const side = (p.side || '').toUpperCase();
                    const sideColor = side === 'BUY' || side === 'LONG' ? '#3fb950' : '#f85149';
                    const pnlVal = Number(p.unrealized_pnl_usd || 0);
                    const pnlColor = pnlVal >= 0 ? '#3fb950' : '#f85149';
                    const notional = Number(p.notional_usd || 0);
                    const entry = Number(p.entry_price || 0);
                    const mark = Number(p.mark_price || 0);
                    const lev = Number(p.leverage || 1);
                    const marginUsd = Number(p.margin_usd || (lev > 0 ? notional / lev : notional));

                    tr.setAttribute('data-pos-symbol', p.symbol);
                    tr.setAttribute('data-entry-price', entry);
                    tr.setAttribute('data-pos-amt', p.position_amt);
                    tr.setAttribute('data-side', side);
                    tr.setAttribute('data-leverage', lev);

                    const isScalp = Boolean(p.is_scalp === true || p.trade_type === 'SCALP' || p.trade_type === 'LIGHTNING' || p.bot_tag === 'LIGHTNING' || (window._currentActiveScalpSymbol && p.symbol === window._currentActiveScalpSymbol));
                    const isNeon = Boolean(p.is_neon === true || p.trade_type === 'NEON' || p.bot_tag === 'NEON' || (window._neonActiveSymbols && window._neonActiveSymbols.has(p.symbol)));
                    if (isScalp) tr.className = 'trade-row-scalp';
                    else if (isNeon) tr.className = 'trade-row-neon';

                    const symbolHtml = renderBotAssetBadge(p.symbol, p);
                    const priceGain = p.price_gain_pct !== undefined ? Number(p.price_gain_pct) : (
                        entry > 0 ? (side === 'BUY' || side === 'LONG' ? ((mark - entry) / entry * 100) : ((entry - mark) / entry * 100)) : 0
                    );
                    const priceGainColor = priceGain >= 0 ? '#3fb950' : '#f85149';
                    const netRoi = p.net_roi_pct !== undefined ? Number(p.net_roi_pct) : (
                        marginUsd > 0 ? ((pnlVal - (notional * 0.0008)) / marginUsd * 100) : 0
                    );
                    const netRoiColor = netRoi >= 0 ? '#3fb950' : '#f85149';
                    const netRoiBg = netRoi >= 0 ? 'rgba(63, 185, 80, 0.12)' : 'rgba(248, 81, 73, 0.12)';

                    tr.innerHTML = `
                        <td>${symbolHtml}</td>
                        <td><span class="badge-regime" style="color: ${sideColor}; font-weight: 700; border: 1px solid ${sideColor};">${side}</span></td>
                        <td style="font-family: var(--font-mono);">${p.position_amt}</td>
                        <td class="pos-cell-notional" style="font-family: var(--font-mono);">$${notional.toFixed(2)}</td>
                        <td style="font-family: var(--font-mono);">$${entry.toFixed(2)}</td>
                        <td class="pos-cell-mark" style="font-family: var(--font-mono);">$${mark.toFixed(2)}</td>
                        <td class="pos-cell-pricegain" style="color: ${priceGainColor}; font-weight: 700; font-family: var(--font-mono);">${priceGain >= 0 ? '+' : ''}${priceGain.toFixed(2)}%</td>
                        <td class="pos-cell-margin" style="font-family: var(--font-mono);">$${marginUsd.toFixed(2)}</td>
                        <td>${p.leverage}x</td>
                        <td class="pos-cell-pnl" style="color: ${pnlColor}; font-weight: 700; font-family: var(--font-mono);">${pnlVal >= 0 ? '+' : ''}$${pnlVal.toFixed(2)}</td>
                        <td class="pos-cell-netroi"><span class="badge-regime" style="color: ${netRoiColor}; font-weight: 700; border: 1px solid ${netRoiColor}; background: ${netRoiBg};">${netRoi >= 0 ? '+' : ''}${netRoi.toFixed(2)}%</span></td>
                        <td>
                            <button class="btn-table-action" style="color: #f85149;" onclick="flattenLivePositions('${p.symbol}')">Close</button>
                        </td>
                    `;
                    posTbody.appendChild(tr);
                });
            }
        }
    }

    if (!window._consolidatedTradesLoadedOnce) {
        loadConsolidatedTradesLedger(false);
    }
}

window.onConsolidatedTradeFilterChange = function () {
    window._dashLiveTradesSig = '';
    loadConsolidatedTradesLedger(true);
};

async function loadConsolidatedTradesLedger(forceRefresh = false) {
    const tradesTbody = document.getElementById('dash-live-trades-tbody');
    if (!tradesTbody) return;
    try {
        const modeSel = document.getElementById('consolidated-mode-filter');
        const botSel = document.getElementById('consolidated-bot-filter');
        const mode = modeSel ? modeSel.value : 'ALL';
        const botId = botSel ? botSel.value : 'ALL';
        const resp = await axios.get('/api/trades/consolidated', {
            params: { mode, bot_id: botId, limit: 120 },
            timeout: 8000,
        });
        const data = resp.data || {};
        if (!data.success) return;
        window._consolidatedTradesLoadedOnce = true;

        const sum = data.summary || {};
        const badgeEl = document.getElementById('consolidated-summary-badge');
        if (badgeEl) {
            const netVal = Number(sum.net_pnl_usd || 0);
            const netTxt = `${netVal >= 0 ? '+' : '-'}$${Math.abs(netVal).toFixed(2)}`;
            badgeEl.textContent = `${sum.live_count ?? 0} LIVE · ${sum.paper_count ?? 0} PAPER · Net ${netTxt} · ${sum.win_rate_pct ?? '0.0'}% WR`;
        }

        if (botSel && Array.isArray(sum.available_bots)) {
            const currentVal = botSel.value;
            const existing = new Set(Array.from(botSel.options).map((o) => o.value));
            sum.available_bots.forEach((b) => {
                if (b.bot_id && !existing.has(b.bot_id)) {
                    const opt = document.createElement('option');
                    opt.value = b.bot_id;
                    opt.textContent = `${b.bot_label || b.bot_id} (${b.total_trades})`;
                    botSel.appendChild(opt);
                    existing.add(b.bot_id);
                }
            });
            botSel.value = currentVal;
        }

        const trades = Array.isArray(data.trades) ? data.trades : [];
        const tradesSig = `${mode}:${botId}:` + trades.map((t) => `${t.bot_id}:${t.trade_id}:${t.execution_mode}:${t.realized_pnl_usd}:${t.timestamp_ms}`).join('|');
        if (!forceRefresh && window._dashLiveTradesSig === tradesSig) {
            return;
        }
        window._dashLiveTradesSig = tradesSig;
        tradesTbody.innerHTML = '';

        if (trades.length === 0) {
            tradesTbody.innerHTML = `
                <tr>
                    <td colspan="11" style="text-align: center; color: var(--text-muted); padding: 18px;">
                        No trades match filter (${mode} / ${botId}). All bots report paper &amp; live trades here automatically.
                    </td>
                </tr>
            `;
            return;
        }

        trades.forEach((t) => {
            const tr = document.createElement('tr');
            if (t.bot_id === 'LIGHTNING') tr.className = 'trade-row-scalp';
            else if (t.bot_id === 'NEON') tr.className = 'trade-row-neon';

            const isLive = String(t.execution_mode || '').toUpperCase() === 'LIVE';
            const modeHtml = isLive
                ? '<span class="badge-regime" style="background: rgba(248, 81, 73, 0.16); color: #ff7b72; border: 1px solid rgba(248, 81, 73, 0.45); font-size: 10px; font-weight: 800;">LIVE</span>'
                : '<span class="badge-regime" style="background: rgba(56, 189, 248, 0.14); color: #38bdf8; border: 1px solid rgba(56, 189, 248, 0.42); font-size: 10px; font-weight: 800;">PAPER</span>';

            const botBadgeHtml = renderBotTagBadge(t, t.symbol);
            const bInfo = resolveBotBadgeInfo(t, t.symbol);
            const symClick = bInfo.botKey === 'KRONOS_AI'
                ? `switchAppView('forecaster')`
                : `window.openNeonCandlesticks('${t.symbol}')`;
            const symHtml = `<strong onclick="${symClick}" style="cursor: pointer; color: ${bInfo.color}; text-decoration: underline dotted ${bInfo.border};">${t.symbol}</strong>`;

            const isBuy = String(t.side || '').toUpperCase() === 'BUY' || String(t.direction || '').toUpperCase() === 'LONG';
            const sideStr = isBuy ? 'BUY' : 'SELL';
            const sideColor = isBuy ? '#3fb950' : '#f85149';

            const entryNum = Number(t.entry_price || 0);
            const exitNum = Number(t.exit_price || entryNum || 0);
            const prec = getAssetPrecisionConfig(entryNum || exitNum).precision;
            const priceText = entryNum > 0 && exitNum > 0 && Math.abs(entryNum - exitNum) > 1e-12
                ? `$${entryNum.toFixed(prec)} &rarr; $${exitNum.toFixed(prec)}`
                : `$${(exitNum || entryNum).toFixed(prec)}`;

            const qty = t.quantity ?? '--';
            const notional = Number(t.notional_usd || 0);
            const fee = Number(t.fee_usd || 0);
            const pnl = Number(t.realized_pnl_usd || 0);
            const pnlColor = pnl > 0.0001 ? '#3fb950' : pnl < -0.0001 ? '#f85149' : '#8b949e';
            const pnlHtml = t.outcome === 'OPEN'
                ? '<span class="badge-regime badge-info" style="font-size: 10px;">OPEN</span>'
                : `<strong style="color: ${pnlColor};">${pnl >= 0 ? '+' : '-'}$${Math.abs(pnl).toFixed(2)}</strong>`;

            const tsStr = String(t.close_time || t.entry_time || '').replace('T', ' ').slice(0, 19);
            const reasonStr = String(t.exit_reason || t.outcome || '--');

            tr.innerHTML = `
                <td style="font-family: var(--font-mono); font-size: 11px; color: var(--text-muted); white-space: nowrap;">${tsStr}</td>
                <td>${modeHtml}</td>
                <td>${botBadgeHtml}</td>
                <td>${symHtml}</td>
                <td><span class="badge-regime" style="color: ${sideColor}; font-weight: 700; border: 1px solid ${sideColor}; font-size: 10px;">${sideStr}</span></td>
                <td style="font-family: var(--font-mono); white-space: nowrap;">${priceText}</td>
                <td style="font-family: var(--font-mono);">${qty}</td>
                <td style="font-family: var(--font-mono);">$${notional.toFixed(2)}</td>
                <td style="font-family: var(--font-mono); font-size: 11px; color: var(--text-muted);">$${fee.toFixed(4)}</td>
                <td style="font-family: var(--font-mono);">${pnlHtml}</td>
                <td style="font-size: 11px; color: var(--text-secondary); white-space: nowrap;">${reasonStr}</td>
            `;
            tradesTbody.appendChild(tr);
        });
    } catch (err) {
        console.warn('Consolidated trades ledger refresh deferred:', err && err.message ? err.message : err);
    }
}

async function loadMacroOverview(retryCount = 0) {
    try {
        const resp = await axios.get('/api/macro/overview', { timeout: 8000 });
        const data = resp.data;
        if (!data || !data.success) return;

        document.getElementById('dash-breadth-val').textContent = data.breadth_pct;
        document.getElementById('dash-breadth-sub').textContent = `${data.coins_above_vwap} of ${data.total_coins} coins above 24h VWAP`;

        const regimeEl = document.getElementById('dash-regime-badge');
        regimeEl.textContent = data.macro_regime;
        regimeEl.className = 'badge-regime';
        if (data.macro_regime === 'BULL_EXPANSION') regimeEl.classList.add('regime-bull');
        else if (data.macro_regime === 'BEAR_DISTRIBUTION') regimeEl.classList.add('regime-bear');
        else regimeEl.classList.add('regime-chop');

        const topRegime = document.getElementById('topbar-regime-pill');
        topRegime.textContent = `REGIME: ${data.macro_regime} (${data.breadth_pct})`;

        const newsStatus = document.getElementById('dash-news-status');
        const newsDesc = document.getElementById('dash-news-desc');
        const topNews = document.getElementById('topbar-news-pill');

        if (data.news_blackout.is_blackout) {
            newsStatus.textContent = 'BLACKOUT ACTIVE';
            newsStatus.style.color = '#f85149';
            newsDesc.textContent = data.news_blackout.reason;
            topNews.textContent = 'NEWS: BLACKOUT';
            topNews.style.color = '#f85149';
        } else {
            newsStatus.textContent = 'CLEAR (SAFE TO TRADE)';
            newsStatus.style.color = '#3fb950';
            newsDesc.textContent = 'No high-impact economic releases within +/- 30m window.';
            topNews.textContent = 'NEWS: CLEAR';
            topNews.style.color = '#3fb950';
        }

        updateStormProtocolUI();
        updateAntiBloatUI();

        const tbody = document.getElementById('macro-table-tbody');
        tbody.innerHTML = '';

        let totalFunding = 0;
        let count = 0;

        data.symbols.forEach(s => {
            totalFunding += s.funding_rate_8h_pct;
            count++;

            const tr = document.createElement('tr');
            tr.id = `macro-row-${s.symbol}`;
            const livePrice = (binanceWsPrices && binanceWsPrices[s.symbol]) ? binanceWsPrices[s.symbol] : s.current_price;
            const prec = getAssetPrecisionConfig(livePrice).precision;

            const aboveBadge = s.above_vwap ?
                '<span class="badge-regime regime-bull">ABOVE VWAP</span>' :
                '<span class="badge-regime regime-bear">BELOW VWAP</span>';

            const pnlColor = s.price_change_24h_pct >= 0 ? '#3fb950' : '#f85149';
            const carryColor = s.carry_verdict === 'FAVORABLE' ? '#3fb950' : (s.carry_verdict === 'PROHIBITIVE' ? '#f85149' : '#d29922');

            tr.innerHTML = `
                <td><strong>${s.symbol}</strong></td>
                <td id="macro-price-${s.symbol}" data-price="${livePrice}" style="font-family: var(--font-mono);">${formatAssetPrice(livePrice, prec)}</td>
                <td style="font-family: var(--font-mono);">${formatAssetPrice(s.vwap_24h, prec)}</td>
                <td>${aboveBadge}</td>
                <td id="macro-change-${s.symbol}" style="color: ${pnlColor}; font-weight: 700; font-family: var(--font-mono);">${s.price_change_24h_pct >= 0 ? '+' : ''}${s.price_change_24h_pct.toFixed(2)}%</td>
                <td style="font-family: var(--font-mono);">$${(s.volume_24h_usdt / 1e6).toFixed(1)}M</td>
                <td style="color: #58a6ff; font-family: var(--font-mono);">${s.funding_rate_8h_pct >= 0 ? '+' : ''}${s.funding_rate_8h_pct.toFixed(4)}%</td>
                <td><span class="badge-regime" style="color: ${carryColor}; border: 1px solid ${carryColor};">${s.carry_verdict}</span></td>
                <td>
                    <button class="btn-table-action" onclick="jumpToForecaster('${s.symbol}')">⚡ Forecast</button>
                </td>
            `;
            tbody.appendChild(tr);
        });

        if (count > 0) {
            const avgFunding = (totalFunding / count);
            document.getElementById('dash-funding-avg').textContent = `${avgFunding >= 0 ? '+' : ''}${avgFunding.toFixed(4)}%`;
        }

        if (typeof loadLearningStats === 'function') loadLearningStats();

        if (data.live_account) {
            renderMacroPortfolioLive(data);
        } else if (typeof loadLiveDashboard === 'function') {
            loadLiveDashboard();
        }
        if (typeof loadGeminiAssessment === 'function') loadGeminiAssessment();
        loadConsolidatedTradesLedger(false);
        if (typeof loadScalperStatus === 'function') {
            loadScalperStatus();
        } else if (typeof loadScalperTelemetry === 'function') {
            loadScalperTelemetry();
        }
    } catch (err) {
        const isTransientNetwork = !err || !err.response || err.code === 'ERR_NETWORK' || err.code === 'ECONNABORTED';
        if (isTransientNetwork && retryCount < 2) {
            setTimeout(() => loadMacroOverview(retryCount + 1), 1500 * (retryCount + 1));
            return;
        }
        const topRegime = document.getElementById('topbar-regime-pill');
        if (topRegime && topRegime.textContent.includes('LOADING')) {
            topRegime.textContent = 'REGIME: RECONNECTING...';
        }
        console.warn('Macro overview refresh deferred (transient connection):', err && err.message ? err.message : err);
    }
}

function jumpToForecaster(symbol) {
    switchAppView('forecaster');
    if (typeof window.selectPureKronosSymbol === 'function') {
        window.selectPureKronosSymbol(symbol);
    }
}

async function updateStormProtocolUI() {
    try {
        const resp = await axios.get('/api/storm/status');
        if (!resp.data || !resp.data.success || !resp.data.status) return;
        const s = resp.data.status;
        const stormPill = document.getElementById('topbar-storm-pill');
        if (!stormPill) return;

        if (s.is_storm_active) {
            const minLeft = Math.ceil(s.seconds_remaining / 60);
            if (s.phase === 'PHASE_1_SHOCK_PAUSE') {
                const pauseMin = Math.ceil(s.pause_seconds_remaining / 60);
                stormPill.innerHTML = `🌊 STORM: PAUSE (${pauseMin}m) · 1M/1S`;
                stormPill.style.color = '#f85149';
                stormPill.style.borderColor = 'rgba(248, 81, 73, 0.6)';
                stormPill.style.background = 'rgba(248, 81, 73, 0.15)';
            } else {
                stormPill.innerHTML = `🌊 STORM: ACTIVE (${minLeft}m) · 1M/1S`;
                stormPill.style.color = '#d29922';
                stormPill.style.borderColor = 'rgba(210, 153, 34, 0.6)';
                stormPill.style.background = 'rgba(210, 153, 34, 0.15)';
            }
        } else {
            stormPill.innerHTML = '🌊 CALM WATERS (6M / 3S)';
            stormPill.style.color = '#00e5ff';
            stormPill.style.borderColor = 'rgba(0, 229, 255, 0.4)';
            stormPill.style.background = 'transparent';
        }
    } catch (e) {
        // silent
    }
}

window.toggleStormProtocol = async function () {
    try {
        const currentResp = await axios.get('/api/storm/status');
        const isActive = currentResp.data?.status?.is_storm_active;
        if (isActive) {
            const ok = await window.showAppConfirm({
                title: 'Disarm Tsunami Storm Protocol',
                message: 'Disarm Tsunami Storm Protocol and return to Normal Waters (6 Macro / 3 Scalp)?',
                confirmText: 'Disarm Storm',
            });
            if (!ok) return;
            const resp = await axios.post('/api/storm/toggle', { action: 'cancel' });
            showStatus('success', resp.data.message || 'Storm mode deactivated.');
        } else {
            const ok = await window.showAppConfirm({
                title: 'Activate Tsunami Storm Protocol',
                message: 'Activate Tsunami Storm Protocol (1-Hour Horizon)?\n\n• Clamps capacity to strictly 1 Macro and 1 Scalp.\n• Enforces a 15-minute shock pause on new entries.\n• Automatically recovers after 60 minutes.',
                confirmText: 'Activate Storm',
                danger: true,
            });
            if (!ok) return;
            const resp = await axios.post('/api/storm/toggle', { duration_minutes: 60, reason: 'Captain Manual Trigger' });
            showStatus('success', resp.data.message || 'Storm mode activated.');
        }
        updateStormProtocolUI();
    } catch (e) {
        showStatus('error', 'Failed toggling storm protocol: ' + e.message);
    }
};

window.updateContraModeUI = function (isActive) {
    const active = Boolean(isActive);
    const topBtn = document.getElementById('topbar-contra-btn');
    const topLabel = document.getElementById('topbar-contra-label');
    const tigerBtn = document.getElementById('tigerContraBtn');
    const tigerText = document.getElementById('tigerContraBtnText');

    if (topBtn) {
        if (active) {
            topBtn.classList.add('active');
            if (topLabel) topLabel.textContent = '🔴 CONTRA: ACTIVE';
        } else {
            topBtn.classList.remove('active');
            if (topLabel) topLabel.textContent = 'CONTRA: OFF';
        }
    }

    if (tigerBtn) {
        if (active) {
            tigerBtn.classList.add('active');
            if (tigerText) tigerText.textContent = '🔴 CONTRA: ACTIVE';
        } else {
            tigerBtn.classList.remove('active');
            if (tigerText) tigerText.textContent = '🔴 CONTRA: OFF';
        }
    }
};

window.toggleContraMode = async function () {
    try {
        const statusResp = await axios.get('/api/contra/status');
        const currentlyActive = Boolean(statusResp.data?.contra_mode);
        const confirmMsg = currentlyActive
            ? 'Disarm Contra Mode?\n\n• Normal execution will be restored (Long -> Long, Short -> Short).'
            : 'ACTIVATE CONTRA TRADING MODE?\n\n• Inverts EVERY trade signal:\n  - If Strategy says LONG -> Buys become SHORTS.\n  - If Strategy says SHORT -> Sells become LONGS.\n• Mirrored Take-Profit & Stop-Loss brackets across entry price.\n• Identical 3x leverage, Kelly sizing, and risk budget.\n• Active across both Macro & Scalper engines.\n\nProceed?';
        const ok = await window.showAppConfirm({
            title: currentlyActive ? 'Disarm Contra Mode' : 'Activate Contra Mode',
            message: confirmMsg,
            confirmText: currentlyActive ? 'Disarm Contra' : 'Activate Contra',
            danger: !currentlyActive,
        });
        if (!ok) return;

        const resp = await axios.post('/api/contra/toggle');
        const newState = Boolean(resp.data?.contra_mode);
        window.updateContraModeUI(newState);
        showStatus('success', resp.data?.message || `Contra Mode is now ${newState ? 'ACTIVE' : 'OFF'}`);
    } catch (e) {
        showStatus('error', 'Failed toggling Contra Mode: ' + e.message);
    }
};

async function updateAntiBloatUI() {
    try {
        const resp = await axios.get('/api/system/anti-bloat');
        if (!resp.data || !resp.data.success || !resp.data.anti_bloat) return;
        const ab = resp.data.anti_bloat;
        const pill = document.getElementById('topbar-antibloat-pill');
        if (!pill) return;

        const report = ab.current_report || {};
        const sev = (report.severity || 'NORMAL').toUpperCase();
        const rss = report.process_rss_mb ? Math.round(report.process_rss_mb) : 0;
        const diskFree = report.disk_free_gb ? report.disk_free_gb.toFixed(1) : 0;
        const origin = resp.data.source === 'AWS_RELAY' ? 'AWS' : 'LOCAL';

        let color = '#26a69a';
        let bg = 'rgba(38, 166, 154, 0.15)';
        let border = 'rgba(38, 166, 154, 0.4)';
        let icon = '🧹';

        if (sev === 'CRITICAL') {
            color = '#f85149';
            bg = 'rgba(248, 81, 73, 0.2)';
            border = 'rgba(248, 81, 73, 0.6)';
            icon = '🚨';
        } else if (sev === 'WARNING') {
            color = '#e3b341';
            bg = 'rgba(227, 179, 65, 0.2)';
            border = 'rgba(227, 179, 65, 0.6)';
            icon = '⚠️';
        }

        pill.innerHTML = `${icon} BLOAT: ${sev} (${rss}MB | ${origin})`;
        pill.title = `Anti-Bloat 24/7 Engine [${origin}]:\nSeverity: ${sev}\nProcess RSS: ${rss}MB\nDisk Free: ${diskFree}GB\nCleans: ${ab.total_cleans_executed || 0}\nReclaimed: ${ab.total_reclaimed_mb || 0}MB\nClick to manually run deep cleanse.`;
        pill.style.color = color;
        pill.style.background = bg;
        pill.style.borderColor = border;
    } catch (e) {
        // silent
    }
}

window.triggerAntiBloatCleanse = async function () {
    const pill = document.getElementById('topbar-antibloat-pill');
    if (pill) pill.innerHTML = '⏳ PURGING BLOAT...';
    try {
        const resp = await axios.post('/api/system/anti-bloat/clean');
        if (resp.data && resp.data.success) {
            const sum = resp.data.clean_summary || {};
            const reclaimed = sum.reclaimed_mb || 0;
            const src = resp.data.source || 'LOCAL';
            showStatus('success', `Anti-Bloat Cleanse Complete [${src}]: Reclaimed ${reclaimed} MB in ${(sum.duration_seconds || 0).toFixed(2)}s (${resp.data.severity_after || 'NORMAL'})`);
        } else {
            showStatus('info', 'Anti-Bloat Cleanse completed.');
        }
    } catch (err) {
        showStatus('error', 'Failed to trigger anti-bloat cleanse: ' + (err.response?.data?.error || err.message));
    } finally {
        updateAntiBloatUI();
    }
};
