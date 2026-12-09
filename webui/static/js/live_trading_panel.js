// =====================================================================
// VIEW 4: REAL LIVE TRADING JAVASCRIPT API & TELEMETRY ENGINE
// =====================================================================

async function loadLiveDashboard() {
    try {
        const resp = await axios.get('/api/live/status');
        const data = resp.data;
        if (!data.success) return;

        liveAutopilotActive = !!(data.autopilot && data.autopilot.enabled);

        if (data.contra_mode !== undefined && window.updateContraModeUI) {
            window.updateContraModeUI(data.contra_mode);
        }

        const errBanner = document.getElementById('live-api-error-banner');
        const errText = document.getElementById('live-api-error-text');
        const ipCode = document.getElementById('live-detected-ip');
        if (!data.connected && data.error) {
            if (errBanner) {
                errBanner.style.display = 'flex';
                if (errText) errText.textContent = data.error;
                const match = data.error.match(/request ip:\s*([0-9.]+)/i);
                if (match && ipCode) ipCode.textContent = match[1];
            }
        } else if (errBanner) {
            errBanner.style.display = 'none';
        }

        const badge = document.getElementById('live-state-badge');
        const btnAuto = document.getElementById('btn-toggle-live-autopilot');
        const cdEl = document.getElementById('live-countdown');
        const intSelect = document.getElementById('live-interval-select');
        const topPill = document.getElementById('topbar-bot-pill');
        const bannerText = document.getElementById('mutual-exclusion-status-text');

        if (intSelect && data.autopilot && data.autopilot.interval_seconds) {
            intSelect.value = String(data.autopilot.interval_seconds);
        }

        const awsPill = document.getElementById('topbar-aws-tap-pill');
        if (awsPill) {
            if (data.aws_tap_active) {
                awsPill.style.display = 'inline-flex';
                awsPill.innerHTML = '<span class="pulse-dot" style="background: #00f0ff;"></span> 🔒 AWS TAP: ACTIVE (13.63.158.94)';
                awsPill.style.color = '#00f0ff';
                awsPill.style.borderColor = 'rgba(0, 240, 255, 0.4)';
            } else {
                awsPill.innerHTML = '<span class="pulse-dot" style="background: #8b949e;"></span> 🔒 AWS TAP: STANDBY';
                awsPill.style.color = '#8b949e';
                awsPill.style.borderColor = 'rgba(255, 255, 255, 0.1)';
            }
        }

        if (liveAutopilotActive) {
            if (dashPortfolioViewMode === 'LIVE' && typeof renderMacroPortfolioLive === 'function') {
                renderMacroPortfolioLive(data);
            }
            if (badge) {
                badge.innerHTML = '<span class="pulse-dot" style="background: #00E676;"></span> LIVE AUTOPILOT ACTIVE';
                badge.style.color = '#00E676';
            }
            if (btnAuto) {
                btnAuto.innerHTML = '🔴 Live Auto-Pilot: ON';
                btnAuto.style.background = '#b62324';
                btnAuto.style.borderColor = '#ff5252';
                btnAuto.style.color = '#ffffff';
            }
            if (topPill) {
                topPill.innerHTML = '<span class="pulse-dot" style="background: #ff5252;"></span> LIVE BINANCE: ACTIVE';
                topPill.classList.add('status-online');
            }
            if (bannerText) {
                bannerText.innerHTML = '<strong style="color: #00E676;">LIVE ACTIVE</strong> — Paper trading daemon is paused. Real capital risk governor and isolated bracket execution engaged.';
            }
        } else {
            if (badge) {
                badge.innerHTML = 'STANDBY (PAUSED)';
                badge.style.color = '#8b949e';
            }
            if (btnAuto) {
                btnAuto.innerHTML = '⏸️ Live Auto-Pilot: PAUSED';
                btnAuto.style.background = '#21262d';
                btnAuto.style.borderColor = '#30363d';
                btnAuto.style.color = '#8b949e';
            }
            if (bannerText) {
                bannerText.innerHTML = 'When Real Live Trading is turned ON, Paper Trading is automatically paused to prevent double-polling, rate-limit burning, and risk conflicts.';
            }
        }

        if (cdEl && data.autopilot) cdEl.textContent = `${data.autopilot.next_scan_seconds}s`;

        const acct = data.live_account || {};
        const walletBal = Number(acct.total_wallet_balance_usd || 0);
        const availBal = Number(acct.available_balance_usd || 0);
        const unrealPnl = Number(acct.unrealized_pnl_usd || 0);
        const marginRatio = Number(acct.margin_ratio_pct || 0);

        const elWallet = document.getElementById('live-wallet-balance-val');
        const elAvail = document.getElementById('live-avail-balance-val');
        const elPnl = document.getElementById('live-unrealized-pnl-val');
        const elMargin = document.getElementById('live-margin-ratio-val');
        const elMarginBadge = document.getElementById('live-margin-ratio-badge');

        if (elWallet) elWallet.textContent = `$${walletBal.toFixed(2)} USDT`;
        if (elAvail) elAvail.textContent = `$${availBal.toFixed(2)} USDT`;
        if (elPnl) {
            elPnl.textContent = `${unrealPnl >= 0 ? '+' : ''}$${unrealPnl.toFixed(2)} USDT`;
            elPnl.style.color = unrealPnl > 0 ? '#3fb950' : (unrealPnl < 0 ? '#f85149' : '#8b949e');
        }
        if (elMargin) elMargin.textContent = `${marginRatio.toFixed(2)}%`;
        if (elMarginBadge) {
            if (marginRatio < 20.0) {
                elMarginBadge.textContent = 'SAFE (< 20%)';
                elMarginBadge.className = 'badge-regime regime-bull';
            } else if (marginRatio < 50.0) {
                elMarginBadge.textContent = 'MODERATE';
                elMarginBadge.className = 'badge-regime regime-chop';
            } else {
                elMarginBadge.textContent = 'CRITICAL RISK (> 50%)';
                elMarginBadge.className = 'badge-regime regime-bear';
            }
        }

        const bnbBal = Number(acct.bnb_balance || 0);
        const bnbActive = Boolean(acct.bnb_fee_discount_active);
        const elBnb = document.getElementById('live-bnb-balance-val');
        const elBnbBadge = document.getElementById('live-bnb-fee-badge');
        if (elBnb) elBnb.textContent = `${bnbBal.toFixed(4)} BNB`;
        if (elBnbBadge) {
            if (bnbActive) {
                elBnbBadge.textContent = '⚡ 10% DISCOUNT ACTIVE';
                elBnbBadge.className = 'badge-regime regime-bull';
            } else {
                elBnbBadge.textContent = 'INACTIVE (USDT DEDUCTION)';
                elBnbBadge.className = 'badge-regime regime-chop';
            }
        }

        if (liveAutopilotActive) {
            const dTitle = document.getElementById('dash-portfolio-title');
            const dEquity = document.getElementById('dash-paper-equity');
            const dStarting = document.getElementById('dash-paper-starting');
            const dPnl = document.getElementById('dash-paper-pnl');
            const dPnlPct = document.getElementById('dash-paper-pnl-pct');
            const dWinLoss = document.getElementById('dash-paper-winloss');
            const dWinRate = document.getElementById('dash-paper-winrate-badge');
            const dTotal = document.getElementById('dash-paper-total-trades');
            const dPF = document.getElementById('dash-paper-profitfactor');
            const dFeeDrag = document.getElementById('dash-paper-fee-drag');
            const dPfSub = document.getElementById('dash-card-pf-sub');

            if (dTitle) dTitle.innerHTML = '<span style="color: #ff5252;">🔴 Real Live Futures Trading & Binance Margin Audit</span>';
            if (dEquity) {
                dEquity.textContent = `$${walletBal.toFixed(2)} USDT`;
                dEquity.style.color = '#00E676';
            }
            if (dStarting) dStarting.textContent = `Available Collateral: $${availBal.toFixed(2)} USDT`;
            if (dPnl) {
                dPnl.textContent = `${unrealPnl >= 0 ? '+' : ''}$${unrealPnl.toFixed(2)}`;
                dPnl.style.color = unrealPnl >= 0 ? '#3fb950' : '#f85149';
            }
            if (dPnlPct) dPnlPct.textContent = `Margin Ratio: ${marginRatio.toFixed(2)}%`;
            if (dWinLoss) dWinLoss.textContent = `${acct.positions ? acct.positions.length : 0} Active Live Contracts`;
            if (dWinRate) dWinRate.textContent = 'Leverage: <=5x';
            if (dTotal) dTotal.textContent = 'Margin Mode: ISOLATED';
            if (dPF) dPF.textContent = `${bnbBal.toFixed(4)} BNB`;
            if (dPfSub) dPfSub.textContent = bnbActive ? '⚡ 10% Discount Active' : 'Standard USDT Fee Deduction';
            if (dFeeDrag) dFeeDrag.textContent = 'Live Telemetry via Binance API /fapi/v2/account';
        }

        const posTbody = document.getElementById('live-active-positions-tbody');
        if (posTbody) {
            const positions = acct.positions || [];
            window._latestLivePositions = positions;
            const posSig = positions.map(p => `${p.symbol}:${p.position_amt}:${p.entry_price}:${p.mark_price}:${p.unrealized_pnl_usd}`).join('|');
            if (window._lastLivePositionsSig !== posSig) {
                window._lastLivePositionsSig = posSig;
                posTbody.innerHTML = '';
                if (positions.length === 0) {
                    posTbody.innerHTML = `
                        <tr>
                            <td colspan="11" style="text-align: center; color: var(--text-muted); padding: 30px;">
                                No active real live positions on Binance Futures. Real positions will appear here when filled.
                            </td>
                        </tr>
                    `;
                } else {
                    positions.forEach(p => {
                        const tr = document.createElement('tr');
                        const side = (p.side || '').toUpperCase();
                        const sideColor = side === 'BUY' || side === 'LONG' ? '#3fb950' : '#f85149';
                        const pnl = Number(p.unrealized_pnl_usd || 0);
                        const pnlColor = pnl >= 0 ? '#3fb950' : '#f85149';
                        const notional = Number(p.notional_usd || 0);
                        const entry = Number(p.entry_price || 0);
                        const mark = Number(p.mark_price || 0);
                        const lev = Number(p.leverage || 1);
                        const margin = Number(p.margin_usd || (lev > 0 ? notional / lev : notional));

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
                            margin > 0 ? ((pnl - (notional * 0.0008)) / margin * 100) : 0
                        );
                        const netRoiColor = netRoi >= 0 ? '#3fb950' : '#f85149';
                        const netRoiBg = netRoi >= 0 ? 'rgba(63, 185, 80, 0.12)' : 'rgba(248, 81, 73, 0.12)';

                        tr.innerHTML = `
                            <td>${symbolHtml}</td>
                            <td><strong style="color: ${sideColor};">${p.side}</strong></td>
                            <td style="font-family: var(--font-mono);">${p.position_amt}</td>
                            <td class="pos-cell-notional" style="font-family: var(--font-mono);">$${notional.toFixed(2)}</td>
                            <td style="font-family: var(--font-mono);">$${entry.toFixed(2)}</td>
                            <td class="pos-cell-mark" style="font-family: var(--font-mono);">$${mark.toFixed(2)}</td>
                            <td class="pos-cell-pricegain" style="color: ${priceGainColor}; font-weight: 700; font-family: var(--font-mono);">${priceGain >= 0 ? '+' : ''}${priceGain.toFixed(2)}%</td>
                            <td><span class="badge-regime" style="color: #58a6ff;">${(p.margin_type || 'isolated').toUpperCase()}</span></td>
                            <td>${p.leverage}x</td>
                            <td class="pos-cell-pnl" style="color: ${pnlColor}; font-weight: 700; font-family: var(--font-mono);">${pnl >= 0 ? '+' : ''}$${pnl.toFixed(2)}</td>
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

        const tradesTbody = document.getElementById('live-trades-tbody');
        if (tradesTbody && data.trade_history) {
            const trades = data.trade_history;
            if (!(trades.length === 0 && (window._lastLiveTradesCount || 0) > 0)) {
                const tradesSig = trades.map(t => `${t.order_id || t.trade_id}:${t.price}:${t.quantity}:${t.realized_pnl_usd}:${t.time}`).join('|');
                if (window._lastLiveTradesSig !== tradesSig) {
                    window._lastLiveTradesSig = tradesSig;
                    window._lastLiveTradesCount = trades.length;
                    if (typeof window.refreshYearlyMatrix === 'function') {
                        window.refreshYearlyMatrix(false);
                    }
                    tradesTbody.innerHTML = '';
                    if (trades.length === 0) {
                        tradesTbody.innerHTML = `
                            <tr>
                                <td colspan="9" style="text-align: center; color: var(--text-muted); padding: 25px;">
                                    Awaiting real executed live trades...
                                </td>
                            </tr>
                        `;
                    } else {
                        trades.forEach(t => {
                            const tr = document.createElement('tr');
                            const isScalp = Boolean(t.is_scalp || t.trade_type === 'SCALP' || t.bot_id === 'LIGHTNING');
                            if (isScalp) tr.className = 'trade-row-scalp';
                            const pnl = Number(t.realized_pnl_usd || t.realizedPnl || 0);
                            let pnlDisplayHtml = '';
                            if (Math.abs(pnl) < 0.0001) {
                                pnlDisplayHtml = '<span class="badge" style="background: rgba(56,139,253,0.15); color: #58a6ff; font-weight: 700; font-size: 10px; padding: 2px 6px; border-radius: 4px; border: 1px solid rgba(56,139,253,0.3);">ENTRY (OPEN)</span>';
                            } else if (pnl > 0) {
                                pnlDisplayHtml = `<strong style="color: #3fb950; font-weight: 700;">+$${pnl.toFixed(2)}</strong>`;
                            } else {
                                pnlDisplayHtml = `<strong style="color: #f85149; font-weight: 700;">-$${Math.abs(pnl).toFixed(2)}</strong>`;
                            }
                            const sideColor = t.side === 'BUY' ? '#3fb950' : '#f85149';
                            const feeAsset = t.fee_asset || t.commissionAsset || 'USDT';
                            const feeText = feeAsset === 'BNB'
                                ? `${t.fee_amount || t.commission || '0'} BNB (~$${Number(t.fee_usd || 0).toFixed(4)})`
                                : `$${Number(t.fee_usd || t.commission || 0).toFixed(4)} USDT`;
                            const botBadgeHtml = renderBotTagBadge(t, t.symbol);
                            const bInfo = resolveBotBadgeInfo(t, t.symbol);
                            const symbolHtml = `<strong onclick="window.openNeonCandlesticks('${t.symbol}')" style="cursor: pointer; color: ${bInfo.color};">${t.symbol}</strong>`;
                            const orderIdHtml = isScalp
                                ? `<code style="color: #388bfd; font-weight: 800;">${t.order_id || t.trade_id} (SCALP)</code>`
                                : `<code style="color: #58a6ff;">${t.order_id || t.trade_id}</code>`;
                            const fillPrice = Number(t.price || t.exit_price || t.entry_price || 0);
                            tr.innerHTML = `
                                <td style="color: var(--text-muted); font-size: 11px;">${(t.time || '').replace('T', ' ').slice(0, 19)}</td>
                                <td>${orderIdHtml}</td>
                                <td>${botBadgeHtml}</td>
                                <td>${symbolHtml}</td>
                                <td><strong style="color: ${sideColor};">${t.side}</strong></td>
                                <td>$${fillPrice.toFixed(getAssetPrecisionConfig(fillPrice).precision)}</td>
                                <td>${t.quantity}</td>
                                <td style="color: var(--text-muted); font-size: 11px;">${feeText}</td>
                                <td style="font-family: var(--font-mono);">${pnlDisplayHtml}</td>
                            `;
                            tradesTbody.appendChild(tr);
                        });
                    }
                }
            }
        }

        if (data.last_cycle && data.last_cycle.decisions && data.last_cycle.decisions.length > 0) {
            renderLiveScanDecisions(data.last_cycle);
        }
    } catch (err) {
        const isTransient = !err || !err.response || err.code === 'ERR_NETWORK' || err.code === 'ECONNABORTED';
        if (isTransient) {
            console.warn('Live trading status refresh deferred (transient connection):', err && err.message ? err.message : err);
        } else {
            console.error('Failed to load live trading status:', err);
        }
    }
}

function renderLiveScanDecisions(cycleData) {
    const tbody = document.getElementById('live-scan-decisions-tbody');
    if (!tbody) return;
    const cycleSig = `${cycleData.timestamp || ''}_${(cycleData.decisions || []).length}`;
    if (window._lastLiveCycleSig === cycleSig) return;
    window._lastLiveCycleSig = cycleSig;
    tbody.innerHTML = '';

    const timeBadge = document.getElementById('live-scan-time-badge');
    if (timeBadge && cycleData.timestamp) {
        timeBadge.textContent = `Last Live Scan: ${cycleData.timestamp.replace('T', ' ').slice(0, 19)} UTC (${cycleData.evaluated_count} coins evaluated)`;
    }

    cycleData.decisions.forEach(d => {
        const tr = document.createElement('tr');
        const verdictBadge = d.approved ?
            '<span class="badge-regime regime-bull">LIVE APPROVED</span>' :
            '<span class="badge-regime regime-bear">VETOED</span>';

        const gateOrTicket = d.approved ?
            `<span style="color: #3fb950; font-weight: 700;">Qty: ${d.ticket.quantity} | Notional: $${d.ticket.notional_usd.toFixed(2)}</span>` :
            `<code style="color: #f85149;">${d.veto_gate || 'VETO'}</code>`;

        tr.innerHTML = `
            <td><strong>${d.symbol}</strong></td>
            <td>${d.side}</td>
            <td>${verdictBadge}</td>
            <td>${gateOrTicket}</td>
            <td style="font-size: 11px; max-width: 320px;">${d.reason}</td>
            <td style="font-size: 11px; color: var(--text-muted); max-width: 250px;">${d.adversarial_notes}</td>
        `;
        tbody.appendChild(tr);
    });

    const g1 = document.getElementById('live-gate-1-badge');
    const g2 = document.getElementById('live-gate-2-badge');
    const g3 = document.getElementById('live-gate-3-badge');
    const g4 = document.getElementById('live-gate-4-badge');
    const g5 = document.getElementById('live-gate-5-badge');
    const g6 = document.getElementById('live-gate-6-badge');

    if (g1) g1.textContent = 'PASS: CLEAR';
    if (g2 && cycleData.breadth_pct) g2.textContent = `PASS: ${cycleData.breadth_pct} (${cycleData.macro_regime})`;

    const vetoGates = cycleData.decisions.map(d => d.veto_gate).filter(Boolean);
    if (g3) g3.textContent = vetoGates.includes('GATE_3_FEE_HURDLE') ? 'AUDIT: 0.04% FILTER ACTIVE' : 'PASS: NET EDGE >= 0.04%';
    if (g4) g4.textContent = vetoGates.includes('GATE_2_FUNDING_DRAG') ? 'AUDIT: CARRY SPIKE FILTERED' : 'PASS: FAVORABLE CARRY';
    if (g5) g5.textContent = vetoGates.includes('GATE_5_KELLY_SIZING') ? 'AUDIT: KELLY CONSTRAINED' : 'PASS: ρ < 0.85';
    if (g6) g6.textContent = vetoGates.includes('GATE_4_RR_RATIO') ? 'AUDIT: RR < 2.0 FILTERED' : 'PASS: RR >= 2.0';
}

async function toggleLiveAutopilot() {
    try {
        const resp = await axios.post('/api/live/toggle', {});
        if (resp.data.success) {
            showStatus('success', resp.data.message);
            loadLiveDashboard();
            if (typeof loadBotDashboard === 'function') loadBotDashboard();
        }
    } catch (err) {
        showStatus('error', 'Failed to toggle live autopilot');
    }
}

async function updateLiveInterval(seconds) {
    try {
        const resp = await axios.post('/api/live/toggle', { interval_seconds: parseInt(seconds) });
        if (resp.data.success) {
            showStatus('success', `Live scan interval set to ${seconds}s`);
            loadLiveDashboard();
        }
    } catch (err) {
        showStatus('error', 'Failed to update live interval');
    }
}

async function triggerLiveScan() {
    const btn = document.getElementById('live-scan-btn');
    if (btn) {
        btn.disabled = true;
        btn.textContent = '⏳ Scanning Live Market...';
    }
    showStatus('info', 'Executing live universe scan with real Binance account balance...');

    try {
        const resp = await axios.post('/api/live/scan', {});
        const data = resp.data;
        if (!data.success) {
            showStatus('error', data.error || 'Live scan failed');
            return;
        }
        showStatus('success', `Live scan complete: Evaluated ${data.evaluated_count} coins. Dispatched ${data.dispatched_count} live brackets.`);
        loadLiveDashboard();
    } catch (err) {
        showStatus('error', 'Live scan request error: ' + err.message);
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.textContent = '⚡ Live Scan Now';
        }
    }
}
window.runLiveScan = triggerLiveScan;

async function flattenLivePositions(symbol = null) {
    const isSingle = Boolean(symbol && typeof symbol === 'string');
    const msg = isSingle
        ? `Close ONLY ${symbol} on Binance Futures and cancel its open orders?`
        : 'EMERGENCY ACTION: Are you sure you want to cancel all open orders and market-flatten ALL live positions on Binance Futures?';
    const ok = await window.showAppConfirm({
        title: isSingle ? `Close Live Position (${symbol})` : 'Emergency Flatten Live Positions',
        message: msg,
        confirmText: isSingle ? `Close ${symbol}` : 'Flatten All Live',
        danger: true,
    });
    if (!ok) return;
    showStatus('info', isSingle ? `Closing ${symbol} on Binance Futures...` : 'Dispatching emergency flatten to Binance Futures...');
    try {
        const payload = isSingle ? { symbol } : {};
        const resp = await axios.post('/api/live/flatten', payload);
        if (resp.data.success) {
            showStatus('success', isSingle ? `${symbol} closed successfully.` : 'Emergency flatten executed successfully.');
            loadLiveDashboard();
        } else {
            showStatus('error', resp.data.error || 'Flatten failed');
        }
    } catch (err) {
        showStatus('error', 'Failed to dispatch flatten: ' + err.message);
    }
}

async function loadLiveTradesHistory() {
    try {
        const resp = await axios.get('/api/live/trades?limit=50');
        if (resp.data.success && resp.data.trades) {
            showStatus('success', `Fetched ${resp.data.trades.length} live Binance trades.`);
            loadLiveDashboard();
        }
    } catch (err) {
        showStatus('error', 'Failed to fetch live trade history');
    }
}
